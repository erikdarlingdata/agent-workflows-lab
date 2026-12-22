"""Generate an n8n export from a workflow file of schema 1 (#148 part 7a).

    python engines/n8n/generate.py workflows/morning-check.json --out engines/n8n/workflows/morning-check.generated.json

generate(doc) returns the export as a dict, and refuses a file that components/workflow-spec/check_workflow.py refuses. The
wiring holds no logic: every call is an HTTP Request node to the step runner (the credential
`Step runner key`, Never Error, On Error continue) or an MCP Client node for a Lite read, every branch is an If node on the
`continue` of the step before (or on a stop, a loop's list or an answer of the ledger, as the sections below say), and every mapping is a
field expression (#123 C40.1: a Set, Split Out, Aggregate, Loop Over Items, Wait and Respond node are in the export too).

How the file's parts become nodes (the names are the ids of the file, and every other node has a comma or a space in its name):
- a runner call has an If `<id>, body fits?` before it (the bytes of its JSON body against MAX_BODY_BYTES, #212). A body over the limit goes to a
  Set `<id>, body too large` that answers `{status: error, continue: false, output: {outcome: body_too_large}}` in place of the call,
  so the stop of the step is the one of any other error. A `go_on` step goes on with no answer, as for a call that did not run.
- a `step` or a `tool` is one call node named by its id. `on_false` stop (the default) puts an If `<id>, continued?` after a
  step, and its false way goes to a Set `<id>, stop` holding `{step, status, outcome}`. `when` puts an If `<id>, when` before it
  and a Set `<id>, skipped` on the false way, which leaves the call node unrun, so a path to it reads null.
- an `effect` entry (GW31) is its own call node, named by its id, that sends finish_step `finished` after the last `around` entry.
  Before the first around entry a call `<id>, begin` sends begin_step (the bodies are interpreter.py's), an If `<id>, begun?` reads
  it, and a Set `<id>, began` keeps the key and the attempt for finish_step. Its false way is a Set `<id>, begin, stop`: already_done
  and in_progress (stale too) stop with status ok and the outcome of `stops`, anything else with status error and outcome
  ledger_failed. A stop of an around entry goes through an If `<id>, around stop, released?`: an outcome in `release_on` sends finish_step
  `failed` first, and any other stop sends none. A refused finish_step is a stop `{<id>, error, ledger_failed}`. `when` on the effect
  is an If `<id>, when` before the claim whose false way skips the whole effect. An effect inside a loop is refused.
- `on_false: end` (GW34) puts the stop record on the NoOp `Run ended`, which goes straight to `Finish run` with report null: no entry
  of `report` runs. Before start_run it is a stop like any other.
- `Start run, stop` reads start_run's decision (GW35): already_succeeded is a clean stop with the outcome already_succeeded, so the
  run ends there (no later entry, no finish_run).
- a `for_each` is a Set `<id>, list`, an If `<id>, any?` (the list has an item and `when` held), a Split Out `<id>, items`, a Loop
  Over Items `<id>, loop` with batch size 1 (the README: one item for each pass of the loop), the `do` list, and a Set `<id>,
  record` that gives `{<as>: {value: element}, <each id of do>: its answer or null}` back to the loop (the element is wrapped, so that
  the Set field of type object takes a text too; collect, key and a whole record read it through `.value`). The done way of the loop goes to an
  Aggregate `<id>, collected` and a Set `<id>` that holds the records (or the keyed or collected form). An empty list or a `when`
  that did not hold goes to a Set `<id>, none` and then to the same Set `<id>`.
- a stop before `start_run` ends the run (a Stop and Error, or a quiet end for a clean `ok` or `empty` stop). After `start_run`
  it goes through the NoOp `Stopped` to the NoOp `Report section`, so that `report` always runs. A stop in `report` goes
  through `Report stopped` to `Finish run`. A stop in an item ends the item. A stop in `approval.then` ends the n8n run. After `Finish run`
  (the ledger answers continue true for a finish that records `failed`) an If `Run stopped?` sends a run that had a stop to a Set
  `Run, stop` and the same end as a stop before `start_run`, so no approval wait follows a stop.
- `ledger.report_before_start` true (GW37, #147 part 9c) with a `report`: a stop of `parts` before start_run with the default on_false has
  its `<id>, clean stop?` If send a clean stop (ok or empty) to a copy of `report`, with no `Start run` and no `Finish run`, in place of
  the quiet end. Each node of the copy ends in `_at_<id of the stop>` (`<id>_at_<stop>, continued?`), the file's ids stay the keys of
  the stop records and a loop's records, and an id of `parts` after the stop reads null. The Set `Run at <stop>, stop` holds the first
  failure of the stop and the copy, else the first clean stop (GW23), and ends the run: a failure on a Stop and Error, any other quietly.
  Any other stop (a failure, an `on_false: end` stop) ends the run with no report, as with the key false.
- `Start run` sends `{call, run_key, workflow_name, scheduled_for, started_by}`: the last two are the paths of `ledger.scheduled_for` and
  `ledger.started_by` (GW21), null when the file leaves one out or the path gives nothing. `Finish run` sends `{call, run_key, workflow_name, stop, report}`
  (rule 7), where `report` is the whole answer of the step that `ledger.report` names (GW22a) and null when the file has no
  `ledger.report` (the ledger step refuses a body with no `report` key). A stop record's status is the top-level status of the
  runner's answer when it is one of the six words, else `error`. `stop` is the first failure of the run, else the first clean stop (GW23). A whole body read from a `go_on` step
  ends in `?? {}`. `approval` follows it: the JWT Wait of the README, with the check of an answer before the decide step.
- the answer of `Check resume` goes through the If `Check resume, checked?` to `Resume?`. An answer refused for its size before the
  check ran (GW28, GW29) takes the false way. Any other answer takes the true way through the NoOp `Check resume, checked`, so its
  last run is the last check that ran, and `Decide input, no answer` reads `resume_check` there.
"""
import argparse
import json
import re
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "components" / "workflow-spec"))
import check_workflow  # noqa: E402  (the checker: an engine part reads a file only after it answers continue true)

RUNNER_URL = "http://host.docker.internal:5199/steps/"
# A plain webhook path: words joined by single slashes. The pattern of webhook_path_problems in tests/test_generate.py, but run on the bare
# name, where that rule runs on the whole path (the name plus the "-generated" suffix). So it also refuses a name that ends in a slash
# ("morning/check/"), which the path rule accepts, because the suffix hides the slash. That is stricter on purpose (#123 C37.2, PR 329 L2).
WEBHOOK_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(/[A-Za-z0-9_-]+)*")
# The runner's own default max_body_bytes (step_runner.DEFAULT_MAX_BODY_BYTES, and the interpreter's MAX_BODY_BYTES): a call whose
# body is over it is not made, and the step stops with status error and outcome body_too_large (#212). A body of exactly this many
# bytes is sent, as the runner refuses only `length > max_body_bytes`. generate(doc, max_body_bytes=...) states another limit.
MAX_BODY_BYTES = 6_000_000
BODY_TOO_LARGE = "body_too_large"
LITE_URL = "http://127.0.0.1:5151/"
NAMESPACE = uuid.UUID("5f0b2d4e-8c1a-4f63-9a57-2d6c1e0b7a90")
RUNNER_CREDENTIAL = {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}}
LITE_CREDENTIAL = {"httpBearerAuth": {"id": "liteMcpToken0001", "name": "Lite MCP token"}}
HOOK_CREDENTIAL = {"httpHeaderAuth": {"id": "morningCheckHook001", "name": "Morning check webhook key"}}
APPROVER_CREDENTIAL = {"jwtAuth": {"id": "approverKey0001", "name": "Approver key"}}
NOW = "$now.toUTC().toFormat(\"yyyy-MM-dd'T'HH:mm:ss'Z'\")"
# the runner waits for a step as long as its limit, so n8n waits longer (wait_limit_problems of test_generate.py checks the rule)
WAIT_MARGIN_SECONDS = 30
# a node that retries on fail makes at least 2 and at most 5 tries in n8n, whatever maxTries is set to
N8N_MAX_TRIES = 5
# the status of a stop record is the runner answer's top-level status when it is one of the six words, else error, as the
# interpreter's stop_of reads it: an output that says ok next to a top-level error (no boolean continue) is a failure
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
STOP_STATUS = "(" + json.dumps(list(STATUS_WORDS)).replace('"', "'") + ".includes($json.status) ? $json.status : 'error')"
# the refusal answered to the approver reads the status of the step's output first, then the runner's own top-level status
REFUSED_STATUS = "$json.output?.status ?? $json.status ?? 'error'"
# The error text of a call that threw, and never n8n's whole error object: the answer to an approver is read outside the flow, and an
# error object of a failed call can hold the request that was made. A text in `error` is the text, an object gives its `message`.
# `x.length` of a list or a text is nothing for the interpreter, which reads a field of an object only, so a path reads `length` through this
LENGTH_OF_OBJECT = "((v) => v !== null && typeof v === 'object' && !Array.isArray(v) ? v.length : undefined)"
ERROR_TEXT = "(typeof $json.error === 'string' ? $json.error : typeof $json.error?.message === 'string' ? $json.error.message : null)"
# GW29 (#243): a check answer refused for its size before the check ran. The runner's 413 has `refused` body_too_large, and the
# `body too large` Set of a call has the outcome body_too_large in its output. Any other answer, with or without an output, is a check.
CHECKED = f"$json.refused !== {json.dumps(BODY_TOO_LARGE)} && $json.output?.outcome !== {json.dumps(BODY_TOO_LARGE)}"
ENTRY_KEYS = ("id", "step", "tool", "for_each", "in", "when", "on_false", "tries", "as", "do", "key", "collect", "effect")
LEDGER_FAILED = "ledger_failed"  # the stop outcome of a ledger call of an effect that was refused (GW31), as interpreter.py and the on-call driver word it
ITEM_FIELD = "value"  # the field that holds a loop's element in the items that Split Out and Loop Over Items pass (see `loop`)
ALREADY_SUCCEEDED = "already_succeeded"  # start_run's decision for a run key that already ended as succeeded (GW35)


def js(value):
    return json.dumps(value, ensure_ascii=False)


def expression(text):
    return "={{ " + text + " }}"


def camel(name):
    head, *tail = re.split(r"[^A-Za-z0-9]+", name)
    return head + "".join(word.capitalize() for word in tail)


class Scope:
    """Where a path is read: the loop that holds the entry (or None) and the ids of that loop's `do` list that ran so far."""

    def __init__(self, loop=None, as_name=None, local=()):
        self.loop, self.as_name, self.local = loop, as_name, set(local)

    def reads_item(self, head):
        """An id of the loop's own `do` list is read as the item of this pass. Any other id, in a loop or not, is read whole."""
        return self.loop is not None and head in self.local


class Builder:
    def __init__(self, doc, limits, max_body_bytes=MAX_BODY_BYTES, config=None):
        self.doc, self.limits, self.max_body_bytes, self.config = doc, limits, max_body_bytes, config or {}
        self.guards = {}  # call node -> (its `body fits?` If, its `body too large` Set)
        self.name = doc["workflow"]
        self.nodes, self.connections, self.names = [], {}, set()
        self.tool_names = {}  # id of a tool entry -> the tool
        self.kinds = {}  # id -> "step", "tool" or "for_each"
        self.go_on = set()  # ids of the steps with on_false go_on
        self.stopped = self.report_stopped = self.ended = None
        self.started = False
        # GW37 (#147 part 9c): ledger.report_before_start true with a report to run. A clean stop of `parts` at or before start_after
        # (the default on_false) runs a copy of `report` with no start_run and no finish_run (build_copies), as interpreter.py does.
        self.report_first = doc["ledger"].get("report_before_start") is True and bool(doc["report"])
        self.copies = []  # (id of the stop, its `clean stop?` If): the copies of report that build_copies makes once the lists are built
        self.suffix = ""  # while a copy is built: `_at_<id of the stop>`, the end of the name of each node an entry of report makes
        self.copy_ids = set()  # the ids of report (and of its loops' `do` lists) that the suffix is added to
        self.not_run = set()  # the ids of `parts` after the stop of the copy being built: they did not run, and a read gives null
        self.copy_stopped = None

    # ---------------------------------------------------------------- nodes and wires
    def add(self, name, type_, version, parameters, **extra):
        if name in self.names:
            # a file id that is also the name of a node of the generator (`Schedule`, `Stopped`): two nodes of one name would ship
            raise Refused([f"the node name {check_workflow.shown(name)} is used twice: an id of the file is also the name of a node the generator makes"])
        self.names.add(name)
        index = len(self.nodes)
        node = {"id": str(uuid.uuid5(NAMESPACE, self.name + "/" + name)), "name": name, "type": type_, "typeVersion": version,
                "position": [240 * (index % 40), 240 * (index // 40)], "parameters": parameters}
        node.update(extra)
        self.nodes.append(node)
        return name

    def wire(self, sources, target):
        # a runner call sits behind its `body fits?` If (size_guard), and what leaves it also leaves its `body too large` Set, which
        # stands in for the answer of a call that was not made (#212)
        sources = list(sources) + [(self.guards[s][1], 0) for s, output in sources if s in self.guards and output == 0]
        target = self.guards[target][0] if target in self.guards else target
        for source, output in sources:
            outputs = self.connections.setdefault(source, {"main": []})["main"]
            while len(outputs) <= output:
                outputs.append([])
            outputs[output].append({"node": target, "type": "main", "index": 0})

    def set_node(self, name, rows):
        assignments = [{"id": str(uuid.uuid5(NAMESPACE, self.name + "/" + name + "/" + key)), "name": key, "value": value, "type": kind}
                       for key, value, kind in rows]
        return self.add(name, "n8n-nodes-base.set", 3.4, {"assignments": {"assignments": assignments}, "includeOtherFields": False, "options": {}})

    def if_node(self, name, condition):
        row = {"id": str(uuid.uuid5(NAMESPACE, self.name + "/" + name + "/condition")), "leftValue": expression(condition), "rightValue": "",
               "operator": {"type": "boolean", "operation": "true", "singleValue": True}}
        return self.add(name, "n8n-nodes-base.if", 2.2, {"conditions": {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict"},
                                                                         "conditions": [row], "combinator": "and"}, "options": {}})

    def noop(self, name):
        return self.add(name, "n8n-nodes-base.noOp", 1, {})

    def stop_error(self, name, message):
        return self.add(name, "n8n-nodes-base.stopAndError", 1, {"errorMessage": expression(message)})

    def step_call(self, name, step, body, tries=None):
        limit = self.limits[step]
        parameters = {"method": "POST", "url": RUNNER_URL + step, "sendBody": True, "specifyBody": "json", "jsonBody": expression("JSON.stringify(" + body + ")"),
                      "options": {"timeout": (limit + WAIT_MARGIN_SECONDS) * 1000, "response": {"response": {"neverError": True, "responseFormat": "json"}}},
                      "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth"}
        extra = {"credentials": RUNNER_CREDENTIAL}
        if tries is not None and tries > N8N_MAX_TRIES:
            raise Refused([f"{check_workflow.shown(name)}: tries {check_workflow.shown(tries)} is more than n8n can make, which is {N8N_MAX_TRIES} at most when a node retries on fail"])
        if tries is not None and tries > 1:
            # n8n makes 2 to 5 tries whatever maxTries says, so one try (GW9) is no retry setting at all
            extra.update({"retryOnFail": True, "maxTries": tries, "waitBetweenTries": 2000})
        extra["onError"] = "continueRegularOutput"
        call = self.add(name, "n8n-nodes-base.httpRequest", 4.2, parameters, **extra)
        self.size_guard(call, body)
        return call

    def size_guard(self, call, body):
        """An If before the runner call that measures the bytes the call sends: the UTF-8 length of the text of its jsonBody,
        JSON.stringify(body). A body over the limit goes to a Set that answers as a runner error with outcome body_too_large, so
        the stop of the step is the one of any other step error and the call is not made (#212). The length is counted by code
        point of the text, since an expression has no Buffer or TextEncoder to rely on."""
        measure = ("(() => { const text = JSON.stringify(" + body + "); let bytes = 0; for (let i = 0; i < text.length; i++) { "
                   "const code = text.charCodeAt(i); bytes += code < 128 ? 1 : code < 2048 ? 2 : code < 55296 || code > 57343 ? 3 : 2; } "
                   "return bytes; })()")
        fits = self.if_node(f"{call}, body fits?", f"{measure} <= {self.max_body_bytes}")
        too_large = self.set_node(f"{call}, body too large", [("status", expression("'error'"), "string"), ("continue", expression("false"), "boolean"),
                                                              ("output", expression("{ outcome: " + js(BODY_TOO_LARGE) + " }"), "object")])
        # a wire made before the call existed (a stop that was routed to "Finish run" first) points at the check, not at the call
        for outputs in self.connections.values():
            for output in outputs["main"]:
                for link in output:
                    if link["node"] == call:
                        link["node"] = fits
        self.wire([(fits, 0)], call)
        self.wire([(fits, 1)], too_large)
        self.guards[call] = (fits, too_large)

    def tool_call(self, name, tool, body):
        parameters = {"serverTransport": "httpStreamable", "endpointUrl": LITE_URL, "authentication": "bearerAuth",
                      "tool": {"__rl": True, "mode": "id", "value": tool}, "inputMode": "json",
                      "jsonInput": expression(body) if body else "{}", "options": {"timeout": 60000}}
        return self.add(name, "@n8n/n8n-nodes-langchain.mcpClient", 1.1, parameters, credentials=LITE_CREDENTIAL, onError="continueRegularOutput")

    # ---------------------------------------------------------------- paths
    def node_of(self, head):
        """The node of an id: in a copy of report (GW37) an id of report ends in the suffix of the copy, so the copies and the report make no
        two nodes of one name. The file's ids stay the keys of a loop's records and the `step` of a stop record."""
        return head + self.suffix if self.suffix and head in self.copy_ids else head

    def read(self, head, scope):
        """The answer of the node of an id of the file. In a copy of report an id of `parts` after the stop did not run: it reads null, and a
        path into it reads nothing, as the interpreter reads it (GW37)."""
        if head in self.not_run:
            return "null"
        node = self.node_of(head)
        return self.answer_of(node, scope.reads_item(node))

    def answer_of(self, node, item):
        """The json of a node, or null when it did not run: a stop, a skipped entry or another way of the loop leaves a node unrun."""
        read = f"$('{node}').item.json" if item else f"$('{node}').first().json"
        return f"(() => {{ try {{ return {read}; }} catch (e) {{ return null; }} }})()"

    def parsed(self, read, tool):
        """What a read of a tool's answer gives: the parsed JSON of the text of the MCP result (`content[0].text`), as the interpreter's lite
        hook gives it to a step (#148 8c, step 2: the pick step wants a parsed answer for each family, and the MCP Client node's result
        is the envelope). n8n 2.50.7's MCP Client parses JSON text itself, so `text` is an object or an array there, and it is used as it
        is; a text is parsed here. The refusals are the hook's: a result whose content is no list, an isError result or one with no text,
        and a text that is not JSON, are {status: error, message} and never an exception; a node that did not run (null) stays null."""
        name = js(tool)
        return ("((j) => { if (j == null) return j; const c = j.content; if (!Array.isArray(c)) return { status: 'error', message: 'the content in the "
                f"result of ' + {name} + ' is not a list' }}; const t = c.find((b) => b?.type === 'text')?.text; const o = t !== null && typeof t === 'object'; "
                f"if (j.isError === true || (!o && typeof t !== 'string')) return {{ status: 'error', message: (o ? JSON.stringify(t) : typeof t === 'string' ? t : {name} + ' gave no text').slice(0, 300) }}; "
                "if (o) return t; try { return JSON.parse(t); } "
                f"catch (e) {{ return {{ status: 'error', message: 'the text of ' + {name} + ' is not JSON' }}; }} }})({read})")

    def path(self, text, scope):
        if text.startswith("$"):
            name, _, field = text[1:].partition(".")
            if name == "run":
                return f"$('Run input').first().json.run?.{field}"
            return {"engine": "'n8n'", "execution_id": "String($execution.id)", "run_key": "'n8n:' + String($execution.id)",
                    "run_at": "$('Run clock').first().json.run_at", "now": NOW, "resume_url": "$execution.resumeUrl"}[name]
        head, *fields = text.split(".")
        if head == scope.as_name:
            return self.walk(f"$('{scope.loop}, loop').item.json.{ITEM_FIELD}", fields)
        if head in self.not_run:
            return self.walk("null", fields)  # an id after the stop of a copy of report (GW37): null, even for a loop that would read `?.<id>` of it
        node = self.node_of(head)
        base = self.read(head, scope)
        if self.kinds.get(node) == "tool":
            base = self.parsed(base, self.tool_names[node])
        if self.kinds.get(node) == "for_each":
            base = f"{base}?.{node}"
            if not fields:
                # a bare read of a loop that did not run (a clean stop before it) is null, as the interpreter's state has it, and not
                # undefined, which JSON.stringify leaves out of a body and which is no body at all as a whole body (#123 C106.1). A loop
                # that a `when` skipped did run to its "none" Set, so it reads [] on both engines and never reaches this null
                base = f"({base} ?? null)"
        return self.walk(base, fields)

    def walk(self, base, fields):
        """`base` read through the fields of a path. A field is a key of an object, as the interpreter reads it: a list or a text has no
        field, so `x.length` of a list is nothing there, and `?.length` of one would be its size. The `length` field reads only an object."""
        for field in fields:
            base = f"{LENGTH_OF_OBJECT}({base})" if field == "length" else f"{base}?.{field}"
        return base

    def body(self, entry, scope):
        """The expression of the body: one path for the whole body, or an object of paths and constants."""
        given = entry.get("in")
        if given is None:
            return "{}"
        if isinstance(given, str):
            # a whole body read from a go_on step is `{}` when that step stopped and left no object (ruling GW20 on #148: the gate
            # gets {} after a to_gate stop, as the interpreter sends), since JSON.stringify(undefined) is no body at all
            if given.split(".")[0] in self.go_on:
                return self.path(given, scope) + " ?? {}"
            whole = self.path(given, scope)
            # a path that reads nothing is {} as a whole body, as the interpreter sends it, and never undefined, which JSON.stringify
            # leaves out and which is no body at all. A null stays null. The item of a loop and a $ value other than $run.<key> always read.
            if given == scope.as_name or given.startswith("$") and not given.startswith("$run."):
                return whole
            return f"((v) => v === undefined ? {{}} : v)({whole})"
        rows = []
        for key, value in given.items():
            if isinstance(value, dict) and "path" in value:
                rows.append(f"{js(key)}: " + self.trimmed(self.path(value["path"], scope), value.get("keep"), value.get("drop"), self.where_of(value.get("where"), scope)))
            elif isinstance(value, dict):
                rows.append(f"{js(key)}: " + js(value["value"]))
            else:
                rows.append(f"{js(key)}: " + self.path(value, scope))
        return "{ " + ", ".join(rows) + " }"

    def where_of(self, where, scope):
        """The JavaScript of the fourth argument of `trimmed`: null, or `[[the names of field], the expression of equals]`."""
        if where is None:
            return "null"
        return f"[{js(where['field'].split('.'))}, {self.path(where['equals'], scope)}]"

    def trimmed(self, read, keep, drop, where="null"):
        """The records of a loop that `read` gives, cut by the rules of components/workflow-spec/project_records.py (#276): what is not a list
        as it is, `where` (null, or the names of a field and the value of `equals`) first keeps only the records that are objects whose field
        reaches a string through objects that is exactly equal to the value (and gives [] when the value is no string), a record that is not an object as it is, `keep` filters the record's keys in the record's own order and adds none, each
        path of `drop` removes its last part from a copy of each object on the way and changes nothing where a part is missing or is not
        an object, and the order of the records is kept. Nothing is deleted in place, so the stored records stay whole. A key is looked
        up with Object.keys and not Object.prototype.hasOwnProperty, since n8n's expression sandbox refuses a `.prototype` access."""
        plain = "(v) => v !== null && typeof v === 'object' && !Array.isArray(v)"
        without = ("(v, p) => { if (!plain(v) || !Object.keys(v).includes(p[0])) return v; "
                   "if (p.length === 1) return Object.fromEntries(Object.entries(v).filter(([k]) => k !== p[0])); "
                   "const inner = without(v[p[0]], p.slice(1)); "
                   "return inner === v[p[0]] ? v : Object.fromEntries(Object.entries(v).map(([k, x]) => [k, k === p[0] ? inner : x])); }")
        cut = ("(r) => { if (!plain(r)) return r; "
               "const kept = keep === null ? r : Object.fromEntries(Object.entries(r).filter(([k]) => keep.includes(k))); "
               "return drop.reduce((o, p) => without(o, p), kept); }")
        parts = [path.split(".") for path in drop or ()]
        # the field is read through objects by Object.keys, as `drop` is, and must be a string: exact equality, no case folding, no trimming
        pick = "(r, f) => f.reduce((o, k) => plain(o) && Object.keys(o).includes(k) ? o[k] : undefined, r)"
        return (f"((records, keep, drop, where) => {{ if (!Array.isArray(records)) return records; const plain = {plain}; const without = {without}; "
                f"const pick = {pick}; "
                "const rows = where === null ? records : records.filter((r) => typeof where[1] === 'string' && pick(r, where[0]) === where[1]); "
                f"return rows.map({cut}); }})({read}, {js(keep)}, {js(parts)}, {where})")

    def continued(self, text, scope):
        return f"{self.read(text, scope)}?.output?.continue === true"

    # ---------------------------------------------------------------- stops
    def stop_record(self, entry_id):
        """The Set node of a stop: `{step, status, outcome}` of the answer that did not continue (rule 3). Its `$json` is that answer."""
        return self.set_node(f"{entry_id}{self.suffix}, stop", [("stop", expression(f"{{ step: {js(entry_id)}, status: {STOP_STATUS}, outcome: $json.output?.outcome ?? null }}"), "object")])

    def end_run(self, record, sources, earlier=None, copy_of=None):
        """A stop before start_run, or in approval.then: the run ends. A clean stop (ok or empty, rule 6) ends it quietly. `earlier` is
        the expression of the stop that the run had already made, for the end at a refused finish_run (#280)."""
        self.wire(sources, record)
        self.end_after(record[:-len(", stop")], [(record, 0)], earlier, copy_of)

    def end_after(self, base, sources, earlier=None, copy_of=None):
        """The end of a run from items that hold the stop record in `stop`: a clean stop ends it quietly, any other stop on a Stop and Error.
        `copy_of` is the id of a stop before start_run in a file with report_before_start true (GW37): its clean stop runs the copy of
        report that build_copies makes, in place of the quiet end, and the copy ends the run."""
        clean = self.if_node(f"{base}, clean stop?", "['ok', 'empty'].includes($json.stop.status)")
        self.wire(sources, clean)
        if copy_of is None:
            self.wire([(clean, 0)], self.noop(f"{base}, ended"))
        else:
            self.copies.append((copy_of, clean))
        # a stop with no outcome (every refusal of the ledger has none) ends the words at the status: trimEnd drops the space that
        # the join leaves, so the text has no space before the period that follows it, and none at its end (#280, review of PR 283)
        message = "('The run stopped at ' + $json.stop.step + ': ' + $json.stop.status + ' ' + ($json.stop.outcome ?? '')).trimEnd()"
        if earlier is not None and earlier != "null":
            # #280: a ledger that refuses finish_run after a failed stop (one cause, such as its database being down, fails the write
            # and then finish_run) keeps the refusal and adds the stop that came first, in the same words, so the error does not name
            # only the ledger. Any stop that is not clean adds it, whatever its status (error, unavailable). A clean earlier stop adds
            # nothing: the refusal is then the only failure.
            message += (" + ((s) => s != null && !['ok', 'empty'].includes(s.status) ? '. The run had stopped before that at '"
                        " + (s.step + ': ' + s.status + ' ' + (s.outcome ?? '')).trimEnd() : '')"
                        f"({earlier})")
        self.wire([(clean, 1)], self.stop_error(f"{base}, failed", message))

    def landing(self, context, ended=False):
        """The node that takes the items of a stop of this context, or None when the stop ends the run. `ended` is a stop of an entry
        with on_false end (GW34): after start_run it goes to the NoOp `Run ended` and on to Finish run, with no report entry."""
        kind = context[0]
        if kind == "parts" and self.started:
            if ended:
                if self.ended is None:
                    self.ended = self.noop("Run ended")
                    self.wire([(self.ended, 0)], "Finish run")
                return self.ended
            if self.stopped is None:
                self.stopped = self.noop("Stopped")
                self.wire([(self.stopped, 0)], "Report section")
            return self.stopped
        if kind == "copy":
            # a stop in the copy of report that runs at the stop `context[1]`: it goes to the end of that run (build_copies)
            if self.copy_stopped is None:
                self.copy_stopped = self.noop(f"Report stopped at {context[1]}")
                self.wire([(self.copy_stopped, 0)], f"Run at {context[1]}, stop")
            return self.copy_stopped
        if kind == "report":
            if self.report_stopped is None:
                self.report_stopped = self.noop("Report stopped")
                self.wire([(self.report_stopped, 0)], "Finish run")
            return self.report_stopped
        return None

    def route_stop(self, record, sources, context, ended=False, copy=False):
        """Where a stop goes: `context` is parts, report, then, a loop's record node, the around run of an effect (GW31), or the copy of
        report that runs at a stop before start_run (GW37). `copy` is a stop of an entry of `parts` before start_run with the default
        on_false, in a file with report_before_start true: a clean one runs the copy of report, any other ends the run as it did."""
        kind, target = context
        if kind == "loop":
            self.wire(sources, record)
            self.wire([(record, 0)], target)
        elif kind == "around":
            # a stop inside an effect's around run goes through its finish_step rule first, and then on where the context of the effect sends it
            self.wire(sources, record)
            self.wire([(record, 0)], self.around_gate(target, ended))
        else:
            land = self.landing(context, ended)
            if land is None:
                self.end_run(record, sources, copy_of=record[:-len(", stop")] if copy else None)
            else:
                self.wire(sources, record)
                self.wire([(record, 0)], land)

    # ---------------------------------------------------------------- entries
    def entries(self, entries, frontier, scope, context):
        """Emit a list. frontier is the (node, output) pairs that feed its first node. Returns the pairs that leave it."""
        by_id = {e["id"]: e for e in entries}
        first_of = {e["effect"]["around"][0]: e for e in entries if "effect" in e}
        real, states = context, {}
        for entry in entries:
            if "effect" in entry:
                if scope.loop is not None:
                    raise Refused([f"{check_workflow.shown(entry['id'])}: an effect inside a loop is not generated (a retried item would claim its key again)"])
                frontier = self.effect_finish(entry, frontier, scope, states[entry["id"]], real)
                context = real
                continue
            if entry["id"] in first_of:
                effect = first_of[entry["id"]]
                states[effect["id"]] = self.effect_begin(effect, by_id, frontier, scope, real)
                frontier, context = states[effect["id"]]["frontier"], ("around", states[effect["id"]])
            frontier = self.entry(entry, frontier, scope, context)
            if context[0] == "parts" and not self.started and entry["id"] == self.doc["ledger"]["start_after"] and scope.loop is None:
                frontier = self.start_run(frontier, scope, context)
        return frontier

    # ---------------------------------------------------------------- effects (GW31)
    def ledger_call(self, name, scope, **fields):
        """A ledger call of an effect: the keys of the body are the ones of the on-call driver and of interpreter.py (call, the call's own
        keys, run_key), and a value that has no answer is JSON null, not a missing key."""
        run_key = self.path(self.doc["ledger"]["run_key"], scope) + " ?? null"
        rows = ", ".join(f"{key}: {value}" for key, value in fields.items())
        return self.step_call(name, self.doc["ledger"]["step"], "{ " + rows + ", run_key: " + run_key + " }")

    def effect_key(self, spec, scope):
        """prefix + the value of key when that is text, else null (the ledger refuses a null key)."""
        return f"((value) => typeof value === 'string' ? {js(spec.get('prefix', ''))} + value : null)({self.path(spec['key'], scope)})"

    def effect_begin(self, entry, by_id, frontier, scope, real):
        """begin_step before the first around entry. `when` of the effect skips the whole effect (no claim, no around entry, no
        finish_step). already_done and in_progress (and stale, as in_progress) stop with status ok and the outcome of `stops`, and any
        other answer (a refusal, no answer, an unknown decision) with status error and outcome ledger_failed."""
        name, spec = entry["id"], entry["effect"]
        skipped = []
        if "when" in entry:
            gate = self.if_node(f"{name}, when", self.continued(entry["when"], scope))
            self.wire(frontier, gate)
            skip = self.set_node(f"{name}, skipped", [])
            self.wire([(gate, 1)], skip)
            skipped, frontier = [(skip, 0)], [(gate, 0)]
        step_name = spec.get("step_name") or by_id[spec["around"][-1]]["step"]
        call = self.ledger_call(f"{name}, begin", scope, call="'begin_step'", step_name=js(step_name), effect_key=self.effect_key(spec, scope),
                                stale_after_seconds=js(spec["stale_after_seconds"]), take_over_stale=js(spec.get("take_over_stale", 1)))
        self.wire(frontier, call)
        ok = self.if_node(f"{name}, begun?", "$json.output?.continue === true")
        self.wire([(call, 0)], ok)
        stops = spec["stops"]
        output = "(typeof $json.output === 'object' && $json.output !== null ? $json.output : {})"
        decision = f"({output}.status === 'ok' ? {output}.decision : null)"
        outcome = (f"{decision} === 'already_done' ? {js(stops['already_done'])} : "
                   f"({decision} === 'in_progress' || {decision} === 'stale') ? {js(stops['in_progress'])} : null")
        record = self.set_node(f"{name}, begin, stop", [("stop", expression(
            f"(() => {{ const outcome = {outcome}; return outcome !== null ? {{ step: {js(name)}, status: 'ok', outcome }} "
            f": {{ step: {js(name)}, status: 'error', outcome: {js(LEDGER_FAILED)} }}; }})()"), "object")])
        self.route_stop(record, [(ok, 1)], real)
        # the key and the attempt that begin_step answered, kept for finish_step
        began = self.set_node(f"{name}, began", [("began", expression("{ effect_key: " + self.effect_key(spec, scope)
                                                                     + ", attempt: $json.output?.attempts ?? null }"), "object")])
        self.wire([(ok, 0)], began)
        return {"name": name, "spec": spec, "real": real, "scope": scope, "frontier": [(began, 0)], "skipped": skipped, "gates": {}, "joins": {}}

    def effect_finish(self, entry, frontier, scope, state, real):
        """finish_step `finished` after the last around entry, when the run went on. A refused one ends the run with ledger_failed."""
        name = entry["id"]
        read = f"$('{name}, began').first().json.began"
        call = self.ledger_call(name, scope, call="'finish_step'", effect_key=f"{read}.effect_key", attempt=f"{read}.attempt", step_status="'finished'")
        self.kinds[name] = "step"
        self.wire(frontier, call)
        scope.local.add(name)
        ok = self.if_node(f"{name}, continued?", "$json.output?.continue === true")
        self.wire([(call, 0)], ok)
        self.route_stop(self.refused_record(f"{name}, stop", name, real), [(ok, 1)], real)
        return [(ok, 0)] + state["skipped"]

    def ledger_failed(self, name):
        return "{ step: " + js(name) + ", status: 'error', outcome: " + js(LEDGER_FAILED) + " }"

    def refused_record(self, label, name, real):
        """The stop record of a refused finish_step. In `report` it also says `replaces`: as interpreter.py's effect node does, the refused
        finish_step replaces the run's stop (ledger_failed) even after an earlier failure of parts, where any other stop keeps the first
        failure (GW23)."""
        rows = [("stop", expression(self.ledger_failed(name)), "object")]
        if real[0] == "report":
            rows.append(("replaces", expression("true"), "boolean"))
        return self.set_node(label, rows)

    def around_join(self, state, ended):
        """Where the stop of an around entry lands after finish_step: the landing of the effect's own context (or the `end` landing)."""
        ended = ended and state["real"][0] == "parts" and self.started
        if ended not in state["joins"]:
            label = state["name"] + (", end stopped" if ended else ", stopped")
            join = self.noop(label)
            land = self.landing(state["real"], ended)
            if land is None:
                self.end_after(label, [(join, 0)])
            else:
                self.wire([(join, 0)], land)
            state["joins"][ended] = join
        return state["joins"][ended]

    def around_gate(self, state, ended):
        """The stop of an around entry (its record is the item): an outcome in release_on sends finish_step `failed` (the effect did not
        happen) and then goes on as the stop it was. Any other stop sends no finish_step, so the key stays begun. A finish_step the ledger
        refuses makes the stop {effect id, error, ledger_failed}."""
        ended = ended and state["real"][0] == "parts" and self.started
        if ended not in state["gates"]:
            name, spec = state["name"], state["spec"]
            label = f"{name}, around end" if ended else f"{name}, around stop"
            gate = self.if_node(f"{label}, released?", f"{js(spec.get('release_on', []))}.includes($json.stop.outcome)")
            read = f"$('{name}, began').first().json.began"
            release = self.ledger_call(f"{label}, release", state["scope"], call="'finish_step'", effect_key=f"{read}.effect_key",
                                       attempt=f"{read}.attempt", step_status="'failed'")
            self.wire([(gate, 0)], release)
            ok = self.if_node(f"{label}, release, continued?", "$json.output?.continue === true")
            self.wire([(release, 0)], ok)
            kept = self.set_node(f"{label}, released", [("stop", expression(f"$('{gate}').first().json.stop"), "object")])
            self.wire([(ok, 0)], kept)
            refused = self.refused_record(f"{label}, release stop", name, state["real"])
            self.wire([(ok, 1)], refused)
            self.wire([(gate, 1), (kept, 0)], self.around_join(state, ended))
            self.wire([(refused, 0)], self.around_join(state, False))
            state["gates"][ended] = gate
        return state["gates"][ended]

    def run_key_of(self, scope):
        """The run_key of start_run and finish_run: the path of ledger.run_key, and JSON null when it gives nothing, as the interpreter sends
        (None for a MISSING path). The `$` names other than $run.<key> always have a value, so they keep the text they had (#123 C63.2)."""
        text = self.doc["ledger"]["run_key"]
        path = self.path(text, scope)
        return path + " ?? null" if not text.startswith("$") or text.startswith("$run.") else path

    def start_run(self, frontier, scope, context):
        ledger = self.doc["ledger"]
        run_key = self.run_key_of(scope)
        # scheduled_for and started_by are paths read like run_key when the file states them (GW21), and null when it leaves one out or the path
        # gives nothing, as the interpreter sends (at_start in interpreter.py)
        schedule = ", ".join(f"{key}: " + (self.path(ledger[key], scope) + " ?? null" if key in ledger else "null") for key in ("scheduled_for", "started_by"))
        call = self.step_call("Start run", ledger["step"],
                              "{ call: 'start_run', run_key: " + run_key + ", workflow_name: " + js(self.name) + ", " + schedule + " }")
        self.wire(frontier, call)
        ok = self.if_node("Start run, continued?", "$json.output?.continue === true")
        self.wire([(call, 0)], ok)
        # GW35: the decision already_succeeded ends the run here (a clean stop: no later entry and no finish_run), with that word as its
        # outcome. Any other answer that does not continue is a stop of start_run, as before.
        done = "$json.output?.decision === " + js(ALREADY_SUCCEEDED)
        record = self.set_node("Start run, stop", [("stop", expression(
            f"{{ step: \"Start run\", status: {done} ? 'ok' : {STOP_STATUS}, outcome: {done} ? {js(ALREADY_SUCCEEDED)} : $json.output?.outcome ?? null }}"), "object")])
        self.route_stop(record, [(ok, 1)], ("parts", None))
        self.started = True
        return [(ok, 0)]

    def entry(self, entry, frontier, scope, context):
        extra = set(entry) - set(ENTRY_KEYS)
        if extra:
            raise Refused([f"{check_workflow.shown(entry['id'])}: {check_workflow.shown(sorted(extra))} is not generated yet"])
        if "for_each" in entry:
            return self.loop(entry, frontier, scope, context)
        name = entry["id"] + self.suffix  # a node of the copy of report ends in the copy's suffix (GW37), else the suffix is empty
        out = []
        if "when" in entry:
            gate = self.if_node(f"{name}, when", self.continued(entry["when"], scope))
            self.wire(frontier, gate)
            skipped = self.set_node(f"{name}, skipped", [])
            self.wire([(gate, 1)], skipped)
            out.append((skipped, 0))
            frontier = [(gate, 0)]
        if "step" in entry:
            if entry.get("on_false") == "go_on":
                self.go_on.add(name)
            call = self.step_call(name, entry["step"], self.body(entry, scope), entry.get("tries"))
            self.kinds[name] = "step"
        else:
            call = self.tool_call(name, entry["tool"], None if "in" not in entry else self.body(entry, scope))
            self.kinds[name] = "tool"
            self.tool_names[name] = entry["tool"]
        if "tool" in entry:
            # The MCP Client node continues on error. A read that fails to connect may hand on the items it was given, and those would
            # be the answer of the read before it, whose `content` a later step reads as this read's data (an `empty` answer for a
            # family that was never read). The Set before the read leaves only a null `content` in its output, so what the read hands on
            # is never an answer, whether or not n8n passes a failed node's input on: the read gives the refusal for content that is no list.
            clear = self.set_node(f"{name}, clear", [("content", expression("null"), "object")])
            self.wire(frontier, clear)
            self.wire([(clear, 0)], call)
        else:
            self.wire(frontier, call)
        scope.local.add(name)
        if "step" in entry and entry.get("on_false", "stop") in ("stop", "end"):
            ok = self.if_node(f"{name}, continued?", "$json.output?.continue === true")
            self.wire([(call, 0)], ok)
            # GW34: an `end` stop goes straight to finish_run, so that no entry of report runs
            copy = self.report_first and context[0] == "parts" and not self.started and entry.get("on_false", "stop") == "stop"
            self.route_stop(self.stop_record(entry["id"]), [(ok, 1)], context, ended=entry.get("on_false") == "end", copy=copy)
            return [(ok, 0)] + out
        return [(call, 0)] + out

    def loop(self, entry, frontier, scope, context):
        name, as_name = entry["id"] + self.suffix, entry["as"]
        # Every element is wrapped as {value: element} before the Split Out, and every read of the `as` name goes through `.value`.
        # Without the wrap, Split Out gives an element that is a bare value (a text of a list of texts) as {items: <the text>}, which
        # a read of the item cannot tell from an object element whose only key is `items`. The wrap is exact for every list (#148 8c).
        listing = self.set_node(f"{name}, list", [("items", expression("(" + self.path(entry["for_each"], scope) + f" ?? []).map((element) => ({{ {ITEM_FIELD}: element }}))"), "array")])
        usable = "Array.isArray($json.items) && $json.items.length > 0"
        if "when" in entry:
            usable = self.continued(entry["when"], scope) + " && " + usable
        # the when of a loop is read where the loop sits, and the list is read in "<id>, list", so the If sees the list in $json
        any_ = self.if_node(f"{name}, any?", usable)
        self.wire(frontier, listing)
        self.wire([(listing, 0)], any_)
        split = self.add(f"{name}, items", "n8n-nodes-base.splitOut", 1, {"fieldToSplitOut": "items", "include": "noOtherFields", "options": {}})
        self.wire([(any_, 0)], split)
        loop = self.add(f"{name}, loop", "n8n-nodes-base.splitInBatches", 3, {"batchSize": 1, "options": {}})
        self.wire([(split, 0)], loop)
        inner = Scope(name, as_name)
        # The record keeps the item of the loop as it is, {value: element}, which is an object for every element. A row of type object
        # that held the bare element failed on a real n8n for a text element ("'fam' expects a object but we got 'blocking'"), and a
        # row of type string would fail an object element. The reads of a record go through `.value` (collect and key below).
        rows = [(as_name, expression(f"$('{name}, loop').item.json"), "object")]
        record = f"{name}, record"
        self.kinds[name] = "for_each"
        end = self.entries(entry["do"], [(loop, 1)], inner, ("loop", record))
        rows += [(item["id"], expression(self.parsed(self.answer_of(item["id"] + self.suffix, True), item["tool"]) if "tool" in item
                                         else self.answer_of(item["id"] + self.suffix, True)), "object") for item in entry["do"]]
        self.set_node(record, rows)
        self.wire(end, record)
        self.wire([(record, 0)], loop)
        collected = self.add(f"{name}, collected", "n8n-nodes-base.aggregate", 1, {"aggregate": "aggregateAllItemData", "destinationFieldName": "records", "options": {}})
        self.wire([(loop, 0)], collected)
        # a whole record (no collect) gives the element under the `as` name again, as the interpreter's record does
        whole = f"(r) => ({{ ...r, {js(as_name)}: r.{as_name}.{ITEM_FIELD} }})"
        records = "($json.records ?? [])"
        keyed = "key" in entry
        if "collect" in entry:
            records = f"{records}.map((r) => r.{entry['collect']})"
        else:
            records = f"{records}.map({whole})"
        if keyed:
            key_head, *key_fields = entry["key"].split(".")
            # a key that starts at the `as` name reads the element of the record, which is under `.value`. A key that starts at another name
            # (an earlier step, a tool or a $ value, which check_workflow.py accepts) is no field of the record, which holds only the `as`
            # name and the ids of `do`: it is read as any path is, from the node that holds it, as the interpreter reads it (#257)
            key = self.walk("r." + key_head + f"?.{ITEM_FIELD}", key_fields) if key_head == as_name else self.path(entry["key"], scope)
            # a key that is no text is its JSON text and a key that reads nothing is "null", as the interpreter makes the key of the
            # record (JavaScript would write "undefined", "[object Object]" or a list of its elements). A number is the exception: JavaScript
            # reads 3.0 as 3 and drops the digits past 2**53, so a number key can differ from the interpreter's text (3.0, 1e20, -0.0). A
            # whole number below 2**53 matches. No workflow here keys a loop on a number.
            key = f"((k) => typeof k === 'string' ? k : JSON.stringify(k ?? null))({key})"
            pairs = f"($json.records ?? []).map((r) => [{key}, r.{entry['collect']}])" if "collect" in entry else f"($json.records ?? []).map((r) => [{key}, ({whole})(r)])"
            value, kind = f"Object.fromEntries({pairs})", "object"
        else:
            value, kind = records, "array"
        final = self.set_node(name, [(name, expression(value), kind)])
        self.wire([(collected, 0)], final)
        none = self.set_node(f"{name}, none", [("records", expression("[]"), "array")])
        self.wire([(any_, 1)], none)
        self.wire([(none, 0)], final)
        scope.local.add(name)
        return [(final, 0)]

    # ---------------------------------------------------------------- sections
    def triggers(self):
        trigger = self.doc["trigger"]
        outputs = []
        if "schedule" in trigger:
            rule = {"field": "cronExpression", "expression": trigger["schedule"]}
        else:
            rule = {"field": "minutes", "minutesInterval": trigger["poll_minutes"]}
        # the schedule is saved switched off and the workflow is not active (the README)
        schedule = self.add("Schedule", "n8n-nodes-base.scheduleTrigger", 1.2, {"rule": {"interval": [rule]}}, disabled=True)
        # GW39 (#148): a schedule or poll run has no body, so each input that config.json names (the value LangGraph and Windmill read from
        # that file) is sent as the run's body. `trigger` is the node's own word and `window_end` is the clock's (the run window step ends
        # the window at the start of the hour), so neither is read from the file. A key that config.json lacks stays absent.
        values = {key: self.config[key] for key in self.doc.get("input", []) if key not in ("trigger", "window_end") and key in self.config}
        rows = [("trigger", "schedule", "string")]
        if values:
            rows.append(("body", expression(js(values)), "object"))
        outputs.append((self.set_node("Trigger, schedule", rows), schedule))
        if trigger.get("manual"):
            hook = self.add("Run by webhook", "n8n-nodes-base.webhook", 2,
                            {"httpMethod": "POST", "path": self.name + "-generated", "authentication": "headerAuth", "responseMode": "onReceived", "options": {}},
                            credentials=HOOK_CREDENTIAL, webhookId=str(uuid.uuid5(NAMESPACE, self.name + "/webhook")))
            outputs.append((self.set_node("Trigger, webhook", [("trigger", "webhook", "string"), ("body", expression("$json.body ?? {}"), "object")]), hook))
        for set_name, source in outputs:
            self.wire([(source, 0)], set_name)
        keys = self.doc.get("input", [])
        run = ", ".join(f"{js(key)}: " + ("$json.trigger" if key == "trigger" else f"$json.body?.{key}") for key in keys)
        self.set_node("Run input", [("run", expression("{ " + run + " }"), "object")])
        self.set_node("Run clock", [("run_at", expression(NOW), "string")])
        for set_name, _ in outputs:
            self.wire([(set_name, 0)], "Run input")
        self.wire([("Run input", 0)], "Run clock")
        return [("Run clock", 0)]

    def stop_expression(self):
        """The stop record of the run, or null when no stop ran (GW23). A run has at most one stop in parts (it goes on to report) and one
        in report, so there are two records at most. The first failure is the record, else the first clean stop (ok or empty): a failure
        in report replaces the clean stop of parts, and nothing replaces a failure."""
        stops = [name for name in (self.stopped, self.report_stopped) if name]
        if self.ended:
            # an `end` stop (GW34) skips report, and nothing stopped before it in parts (a stop ends the list), so it is the run's stop alone
            return f"({self.answer_of(self.ended, False)}?.stop ?? null) ?? ({self.stops_of(stops)})"
        return self.stops_of(stops)

    def stops_of(self, stops):
        if not stops:
            return "null"
        reads = [f"{self.answer_of(name, False)}?.stop ?? null" for name in stops]
        if len(reads) == 1:
            return reads[0]
        # a stop of report that `replaces` (a refused finish_step, as interpreter.py's effect node) is the run's stop after any earlier one
        replaces = f"{self.answer_of(stops[1], False)}?.replaces === true"
        return ("(() => { const first = " + reads[0] + "; const second = " + reads[1] + "; const failed = (stop) => stop != null && !['ok', 'empty'].includes(stop.status); "
                "return " + replaces + " && second != null ? second : failed(first) ? first : failed(second) ? second : first ?? second; })()")

    def finish(self, scope):
        ledger = self.doc["ledger"]
        stop = self.stop_expression()
        # the whole answer of the step that ledger.report names (GW22a, a step of report: the checker refuses any other name), and null
        # when the file has no ledger.report: the ledger step refuses a body that leaves the key out (pick_run_status wants stop and
        # report both, null when there is none)
        report = ", report: " + (self.path(ledger["report"], scope) if "report" in ledger else "null")
        body = ("{ call: 'finish_run', run_key: " + self.run_key_of(scope) + ", workflow_name: " + js(self.name)
                + ", stop: " + stop + report + " }")
        return self.step_call("Finish run", ledger["step"], body)

    def approval(self, scope):
        approval = self.doc["approval"]
        after = self.answer_of(approval["after"], False)
        wanted = self.if_node("Approval wanted?", f"{after}?.output?.continue === true")
        state = self.set_node("Wait state", [("waiting_for_approval", expression("true"), "boolean")])
        self.wire([(wanted, 0)], state)
        wait = self.add("Wait for approval", "n8n-nodes-base.wait", 1.1,
                        {"resume": "webhook", "httpMethod": "POST", "incomingAuthentication": "jwtAuth", "responseMode": "responseNode",
                         "limitWaitTime": True, "limitType": "atSpecifiedTime", "maxDateAndTime": expression(f"{after}?.output?.wait_until"), "options": {}},
                        webhookId=str(uuid.uuid5(NAMESPACE, self.name + "/wait")), credentials=APPROVER_CREDENTIAL)
        self.wire([(state, 0)], wait)
        came = self.if_node("Answer came?", "$json.headers != null")
        self.wire([(wait, 0)], came)
        check = self.step_call("Check resume", approval["check"],
                               "{ authorization: $json.headers.authorization ?? null, body: $json.body ?? null, requests: " + after + "?.output?.requests }")
        self.wire([(came, 0)], check)
        # GW28 and GW29 (#243): an answer refused for its size before the check ran is no check, so it never replaces the check
        # before it. Every other answer passes the NoOp `Check resume, checked`, whose last run is the last check that ran.
        checked = self.if_node("Check resume, checked?", CHECKED)
        self.wire([(check, 0)], checked)  # the `body too large` Set of the call is wired here too (wire, #212)
        counted = self.noop("Check resume, checked")
        self.wire([(checked, 0)], counted)
        resume = self.if_node("Resume?", "$json.output?.continue === true")
        self.wire([(counted, 0), (checked, 1)], resume)
        accepted = self.add("Answer the approver, accepted", "n8n-nodes-base.respondToWebhook", 1.1,
                            {"respondWith": "json", "responseBody": expression("JSON.stringify({ status: 'ok', accepted: true })"), "options": {"responseCode": 200}})
        refused = self.add("Answer the approver, refused", "n8n-nodes-base.respondToWebhook", 1.1,
                           {"respondWith": "json", "responseBody": expression("JSON.stringify({ status: " + REFUSED_STATUS + ", reasons: $json.output?.reasons ?? [" + ERROR_TEXT + " ?? 'the check gave no answer'] })"),
                            "options": {"responseCode": 403}})
        self.wire([(resume, 0)], accepted)
        self.wire([(resume, 1)], refused)
        self.wire([(refused, 0)], state)
        last = "$('Wait for approval').last().json"
        signed = self.set_node("Decide input, signed", [
            ("requests", expression(f"{after}?.output?.requests"), "array"),
            ("jwt_payload", expression("$('Check resume').last().json.output?.jwt_payload"), "object"),
            ("authorization", expression(f"{last}.headers.authorization ?? ('Bearer ' + (typeof {last}.body === 'string' ? JSON.parse({last}.body) : {last}.body).token)"), "string"),
            # GW26: a flow built from a workflow file sends all five decide keys on every path, as the interpreter and the Windmill
            # decide input do (a missing resume_check reads as null and a missing wait_ran_out as false, so the decision is the same)
            ("resume_check", expression("$('Check resume').last().json.output ?? null"), "object"),
            ("wait_ran_out", expression("false"), "boolean")])
        self.wire([(accepted, 0)], signed)
        silent = self.set_node("Decide input, no answer", [
            ("requests", expression(f"{after}?.output?.requests"), "array"),
            ("jwt_payload", expression("null"), "object"),
            ("authorization", expression("null"), "string"),
            ("resume_check", expression("$('Check resume, checked').isExecuted ? ($('Check resume, checked').last().json.output ?? null) : null"), "object"),
            ("wait_ran_out", expression("$('Wait for approval').isExecuted"), "boolean")])
        self.wire([(came, 1)], silent)
        decide = self.step_call("decide", approval["decide"], "$json")
        self.wire([(signed, 0), (silent, 0)], decide)
        self.kinds["decide"] = "step"
        inner = Scope()
        inner.local.add("decide")
        end = self.entries(approval["then"], [(decide, 0)], inner, ("then", None))
        done = self.noop("Approval done")
        self.wire(end, done)
        return wanted, [(wanted, 1)]

    def build_copies(self):
        """GW37: one copy of `report` for each stop before start_run that has the default on_false (the interpreter's report_first). It
        starts at the `clean stop?` If of the stop and runs the entries of report with no start_run and no finish_run. Each node of it
        ends in `_at_<id of the stop>`. An id of `parts` after the stop did not run, so a read of it gives null. The run ends with the first
        stop of the two (GW23): the first failure, else the first clean stop. A failure ends it on a Stop and Error, a clean stop quietly."""
        parts = [e["id"] for e in self.doc["parts"]]
        ids = set()

        def collect(entries):
            for e in entries:
                ids.add(e["id"])
                collect(e.get("do", []))
        collect(self.doc["report"])
        for stop_id, clean in self.copies:
            self.suffix, self.copy_ids, self.copy_stopped = f"_at_{stop_id}", ids, None
            self.not_run = set(parts[parts.index(stop_id) + 1:])
            frontier = self.entries(self.doc["report"], [(clean, 0)], Scope(), ("copy", stop_id))
            self.suffix, self.copy_ids, self.not_run = "", set(), set()
            stops = [name for name in (f"{stop_id}, stop", self.copy_stopped) if name]
            record = self.set_node(f"Run at {stop_id}, stop", [("stop", expression(self.stops_of(stops)), "object")])
            self.end_run(record, frontier)

    def build(self):
        frontier = self.triggers()
        scope = Scope()
        self.noop("Report section")  # created first so that the stops of parts can name it, and wired below
        frontier = self.entries(self.doc["parts"], frontier, scope, ("parts", None))
        self.wire(frontier, "Report section")
        frontier = [("Report section", 0)]
        frontier = self.entries(self.doc["report"], frontier, scope, ("report", None))
        self.build_copies()
        finish = self.finish(scope)
        self.wire(frontier, finish)
        ok = self.if_node("Finish run, continued?", "$json.output?.continue === true")
        self.wire([(finish, 0)], ok)
        stop = self.stop_expression()
        self.end_run(self.stop_record("Finish run"), [(ok, 1)], stop)
        onward = [(ok, 0)]
        if stop != "null":
            # the ledger answers continue true for a finish_run that records `failed`, so a stop of parts or report ends the run here
            # (rules 3 and 5, GW5: the run ends here, and no approval follows a stop)
            stopped = self.if_node("Run stopped?", f"({stop}) != null")
            self.wire(onward, stopped)
            self.end_run(self.set_node("Run, stop", [("stop", expression(stop), "object")]), [(stopped, 0)])
            onward = [(stopped, 1)]
        if "approval" in self.doc:
            wanted, none = self.approval(scope)
            self.wire(onward, wanted)
            self.wire(none, self.noop("No approval to wait for"))
        else:
            self.wire(onward, self.noop("Run finished"))
        return {"id": camel(self.name) + "Gen001", "name": f"lab: {self.name.replace('-', ' ')} (generated)", "active": False,
                "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "all", "saveDataErrorExecution": "all",
                             "saveManualExecutions": True, "timezone": "UTC"},
                "nodes": self.nodes, "connections": self.connections, "pinData": {}}


def load_limits(steps_file=None):
    path = steps_file or ROOT / "engines" / "step-runner" / "steps.json"
    return {s["name"]: s["timeout_seconds"] for s in json.loads(Path(path).read_text(encoding="utf-8"))["steps"]}


def load_config(workflow):
    """engines/<workflow>/config.json, the file that the LangGraph drivers and the Windmill schedule read their run inputs from (GW39,
    #148), or {} for a workflow that has none."""
    path = ROOT / "engines" / workflow / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


class Refused(ValueError):
    """The file is refused: `reasons` are the checker's reasons, the same text that check_workflow.py prints for the file (#376 L2), or the one
    reason of a file the checker takes and the generator does not make (a name that starts with '=', a name that is no plain webhook path, a
    node name used twice, tries above 5, an effect inside a loop, a key that is not generated yet). A value of the file is in a reason only
    through check_workflow.shown, at most 60 characters (#376)."""

    def __init__(self, reasons):
        super().__init__("the workflow file is refused: " + "; ".join(reasons))
        self.reasons = reasons


def one_line(text):
    """The text with each character that does not print (a newline, a tab, an escape, a lone surrogate) written as its escape, so a key of the
    file with a line end in it stays inside its own line."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def generate(doc, limits=None, max_body_bytes=MAX_BODY_BYTES, config=None):
    """The n8n export of a workflow file. Raises Refused (a ValueError), with the reasons of the checker or the one reason of the generator, for a file it refuses. `config` is the
    config.json of the workflow (read from engines/<workflow>/ when it is None): see Builder.triggers."""
    steps, tools = check_workflow.load_names()
    reasons = check_workflow.evaluate(doc, steps, tools)
    if reasons:
        raise Refused(reasons)
    if doc["workflow"].startswith("="):
        # the name is the webhook path, and n8n reads a parameter that starts with "=" as an expression
        raise Refused([f"the workflow name {check_workflow.shown(doc['workflow'])} starts with '=', which n8n reads as an expression in the webhook path"])
    if not WEBHOOK_PATH.fullmatch(doc["workflow"]):
        # the checker takes any name with text in it, as the other engines do. Here the name is the head of the webhook path, and the
        # pattern of webhook_path_problems in the tests (#123 C37.2) keeps a space, an empty part or a slash at either end out of the export.
        # It is run on the bare name, so a trailing slash is refused here although the path rule accepts it behind the suffix (PR 329 L2)
        raise Refused([f"the workflow name {check_workflow.shown(doc['workflow'])} is not a plain webhook path: n8n needs words of letters, digits, '_' and '-' "
                       "joined by single slashes, the first starting with a letter or digit"])
    return Builder(doc, limits or load_limits(), max_body_bytes, load_config(doc["workflow"]) if config is None else config).build()


def render(export):
    """The bytes of the export file: two-space indent, the key order of generate(), LF line ends, one final newline."""
    return (json.dumps(export, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the n8n export of a workflow file.")
    parser.add_argument("file")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    # The checker's own reader, so a file it accepts (a BOM, or UTF-16 from a PowerShell 5 redirect) is read here too
    try:
        data = Path(args.file).read_bytes()
    except OSError as e:
        # a file that is not there, a folder or a file the account may not read: one line, not a traceback
        print(f"{args.file}: not read: {e.strerror or type(e).__name__}", file=sys.stderr)
        return 1
    try:
        doc = json.loads(check_workflow.decode(data))
    except ValueError as e:
        # a file that reads but does not decode (not UTF-8 or UTF-16) or parse: the same one line as a failed read, with the place of the
        # error at most, never the bytes or the text of the file
        why = "not UTF-8 or UTF-16 text" if isinstance(e, UnicodeError) else "not JSON"
        place = f" (line {e.lineno}, column {e.colno})" if isinstance(e, json.JSONDecodeError) else ""
        print(f"{args.file}: not read: {why}{place}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict):
        # a list, a text, a number or null at the top: a ValueError later would carry the text of the file into a traceback
        print(f"{args.file}: not read: the top level of a workflow file is a JSON object, and this one is not", file=sys.stderr)
        return 1
    try:
        export = generate(doc)
    except Refused as e:
        # The reasons, one line each: those of the checker, or the one reason of the generator (a name, node name, tries or entry key it does
        # not make). They name the keys, ids and paths of the file and show a value at most 60 characters long (check_workflow.shown), the
        # same text as `python check_workflow.py <file>` for the checker's. No traceback, no export.
        for each in e.reasons:
            print(f"{args.file}: refused: {one_line(each)}", file=sys.stderr)
        return 1
    Path(args.out).write_bytes(render(export))
    return 0


if __name__ == "__main__":
    sys.exit(main())
