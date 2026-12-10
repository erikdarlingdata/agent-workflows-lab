"""Generate an n8n export from a workflow file of schema 1 (#148 part 7a).

    python engines/n8n/generate.py workflows/morning-check.json --out engines/n8n/workflows/morning-check.generated.json

generate(doc) returns the export as a dict, and refuses a file that components/workflow-spec/check_workflow.py refuses. The
wiring holds no logic, as the hand export does not: every call is an HTTP Request node to the step runner (the credential
`Step runner key`, Never Error, On Error continue) or an MCP Client node for a Lite read, every branch is an If node on the
`continue` of the step before, and every mapping is a field expression.

How the file's parts become nodes (the names are the ids of the file, and every other node has a comma or a space in its name):
- a runner call has an If `<id>, body fits?` before it (the bytes of its JSON body against MAX_BODY_BYTES, #212). A body over the limit goes to a
  Set `<id>, body too large` that answers `{status: error, continue: false, output: {outcome: body_too_large}}` in place of the call,
  so the stop of the step is the one of any other error. A `go_on` step goes on with no answer, as for a call that did not run.
- a `step` or a `tool` is one call node named by its id. `on_false` stop (the default) puts an If `<id>, continued?` after a
  step, and its false way goes to a Set `<id>, stop` holding `{step, status, outcome}`. `when` puts an If `<id>, when` before it
  and a Set `<id>, skipped` on the false way, which leaves the call node unrun, so a path to it reads null.
- a `for_each` is a Set `<id>, list`, an If `<id>, any?` (the list has an item and `when` held), a Split Out `<id>, items`, a Loop
  Over Items `<id>, loop` with batch size 1 (the README: one item for each pass of the loop), the `do` list, and a Set `<id>,
  record` that gives `{<as>: item, <each id of do>: its answer or null}` back to the loop. The done way of the loop goes to an
  Aggregate `<id>, collected` and a Set `<id>` that holds the records (or the keyed or collected form). An empty list or a `when`
  that did not hold goes to a Set `<id>, none` and then to the same Set `<id>`.
- a stop before `start_run` ends the run (a Stop and Error, or a quiet end for a clean `ok` or `empty` stop). After `start_run`
  it goes through the NoOp `Stopped` to the NoOp `Report section`, so that `report` always runs. A stop in `report` goes
  through `Report stopped` to `Finish run`. A stop in an item ends the item. A stop in `approval.then` ends the n8n run. After `Finish run`
  (the ledger answers continue true for a finish that records `failed`) an If `Run stopped?` sends a run that had a stop to a Set
  `Run, stop` and the same end as a stop before `start_run`, so no approval wait follows a stop.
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
# the runner waits for a step as long as its limit, so n8n waits longer (the wiring test of the hand export checks the same rule)
WAIT_MARGIN_SECONDS = 30
# a node that retries on fail makes at least 2 and at most 5 tries in n8n, whatever maxTries is set to
N8N_MAX_TRIES = 5
# the status of a stop record is the runner answer's top-level status when it is one of the six words, else error, as the
# interpreter's stop_of reads it: an output that says ok next to a top-level error (no boolean continue) is a failure
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
STOP_STATUS = "(" + json.dumps(list(STATUS_WORDS)).replace('"', "'") + ".includes($json.status) ? $json.status : 'error')"
# the refusal answered to the approver keeps the read of the hand export (REFUSED_FIELDS of test_morning_check_workflow)
REFUSED_STATUS = "$json.output?.status ?? $json.status ?? 'error'"
# GW29 (#243): a check answer refused for its size before the check ran. The runner's 413 has `refused` body_too_large, and the
# `body too large` Set of a call has the outcome body_too_large in its output. Any other answer, with or without an output, is a check.
CHECKED = f"$json.refused !== {json.dumps(BODY_TOO_LARGE)} && $json.output?.outcome !== {json.dumps(BODY_TOO_LARGE)}"
ENTRY_KEYS = ("id", "step", "tool", "for_each", "in", "when", "on_false", "tries", "as", "do", "key", "collect")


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
    def __init__(self, doc, limits, max_body_bytes=MAX_BODY_BYTES):
        self.doc, self.limits, self.max_body_bytes = doc, limits, max_body_bytes
        self.guards = {}  # call node -> (its `body fits?` If, its `body too large` Set)
        self.name = doc["workflow"]
        self.nodes, self.connections, self.names = [], {}, set()
        self.kinds = {}  # id -> "step", "tool" or "for_each"
        self.go_on = set()  # ids of the steps with on_false go_on
        self.stopped = self.report_stopped = None
        self.started = False

    # ---------------------------------------------------------------- nodes and wires
    def add(self, name, type_, version, parameters, **extra):
        if name in self.names:
            # a file id that is also the name of a node of the generator (`Schedule`, `Stopped`): two nodes of one name would ship
            raise ValueError(f"the node name {name!r} is used twice: an id of the file is also the name of a node the generator makes")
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
            raise ValueError(f"{name}: tries {tries} is more than n8n can make, which is {N8N_MAX_TRIES} at most when a node retries on fail")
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
    def answer_of(self, node, item):
        """The json of a node, or null when it did not run: a stop, a skipped entry or another way of the loop leaves a node unrun."""
        read = f"$('{node}').item.json" if item else f"$('{node}').first().json"
        return f"(() => {{ try {{ return {read}; }} catch (e) {{ return null; }} }})()"

    def path(self, text, scope):
        if text.startswith("$"):
            name, _, field = text[1:].partition(".")
            if name == "run":
                return f"$('Run input').first().json.run?.{field}"
            return {"engine": "'n8n'", "execution_id": "String($execution.id)", "run_key": "'n8n:' + String($execution.id)",
                    "run_at": "$('Run clock').first().json.run_at", "now": NOW, "resume_url": "$execution.resumeUrl"}[name]
        head, *fields = text.split(".")
        tail = "".join("?." + field for field in fields)
        if head == scope.as_name:
            return f"$('{scope.loop}, loop').item.json{tail}"
        base = self.answer_of(head, scope.reads_item(head))
        if self.kinds.get(head) == "for_each":
            base = f"{base}?.{head}"
        return base + tail

    def body(self, entry, scope):
        """The expression of the body: one path for the whole body, or an object of paths and constants."""
        given = entry.get("in")
        if given is None:
            return "{}"
        if isinstance(given, str):
            # a whole body read from a go_on step is `{}` when that step stopped and left no object (ruling GW20 on #148: the gate
            # gets {} after a to_gate stop, as the hand export sends), since JSON.stringify(undefined) is no body at all
            if given.split(".")[0] in self.go_on:
                return self.path(given, scope) + " ?? {}"
            return self.path(given, scope)
        rows = [f"{js(key)}: " + (js(value["value"]) if isinstance(value, dict) else self.path(value, scope)) for key, value in given.items()]
        return "{ " + ", ".join(rows) + " }"

    def continued(self, text, scope):
        return f"{self.answer_of(text, scope.reads_item(text))}?.output?.continue === true"

    # ---------------------------------------------------------------- stops
    def stop_record(self, entry_id):
        """The Set node of a stop: `{step, status, outcome}` of the answer that did not continue (rule 3). Its `$json` is that answer."""
        return self.set_node(f"{entry_id}, stop", [("stop", expression(f"{{ step: {js(entry_id)}, status: {STOP_STATUS}, outcome: $json.output?.outcome ?? null }}"), "object")])

    def end_run(self, record, sources):
        """A stop before start_run, or in approval.then: the run ends. A clean stop (ok or empty, rule 6) ends it quietly."""
        self.wire(sources, record)
        clean = self.if_node(f"{record[:-len(', stop')]}, clean stop?", "['ok', 'empty'].includes($json.stop.status)")
        self.wire([(record, 0)], clean)
        self.wire([(clean, 0)], self.noop(f"{record[:-len(', stop')]}, ended"))
        message = "'The run stopped at ' + $json.stop.step + ': ' + $json.stop.status + ' ' + ($json.stop.outcome ?? '')"
        self.wire([(clean, 1)], self.stop_error(f"{record[:-len(', stop')]}, failed", message))

    def route_stop(self, record, sources, context):
        """Where a stop goes: `context` is parts, report, then, or a loop's record node."""
        kind, target = context
        if kind == "loop":
            self.wire(sources, record)
            self.wire([(record, 0)], target)
        elif kind == "parts" and self.started:
            if self.stopped is None:
                self.stopped = self.noop("Stopped")
                self.wire([(self.stopped, 0)], "Report section")
            self.wire(sources, record)
            self.wire([(record, 0)], self.stopped)
        elif kind == "report":
            if self.report_stopped is None:
                self.report_stopped = self.noop("Report stopped")
                self.wire([(self.report_stopped, 0)], "Finish run")
            self.wire(sources, record)
            self.wire([(record, 0)], self.report_stopped)
        else:
            self.end_run(record, sources)

    # ---------------------------------------------------------------- entries
    def entries(self, entries, frontier, scope, context):
        """Emit a list. frontier is the (node, output) pairs that feed its first node. Returns the pairs that leave it."""
        for entry in entries:
            frontier = self.entry(entry, frontier, scope, context)
            if context[0] == "parts" and not self.started and entry["id"] == self.doc["ledger"]["start_after"] and scope.loop is None:
                frontier = self.start_run(frontier, scope, context)
        return frontier

    def start_run(self, frontier, scope, context):
        ledger = self.doc["ledger"]
        run_key = self.path(ledger["run_key"], scope)
        # scheduled_for and started_by are paths read like run_key when the file states them (GW21), and null when it leaves one out or the path
        # gives nothing, as the interpreter sends (at_start in interpreter.py)
        schedule = ", ".join(f"{key}: " + (self.path(ledger[key], scope) + " ?? null" if key in ledger else "null") for key in ("scheduled_for", "started_by"))
        call = self.step_call("Start run", ledger["step"],
                              "{ call: 'start_run', run_key: " + run_key + ", workflow_name: " + js(self.name) + ", " + schedule + " }")
        self.wire(frontier, call)
        ok = self.if_node("Start run, continued?", "$json.output?.continue === true")
        self.wire([(call, 0)], ok)
        self.route_stop(self.stop_record("Start run"), [(ok, 1)], ("parts", None))
        self.started = True
        return [(ok, 0)]

    def entry(self, entry, frontier, scope, context):
        extra = set(entry) - set(ENTRY_KEYS)
        if extra:
            raise ValueError(f"{entry['id']}: {sorted(extra)} is not generated yet")
        if "for_each" in entry:
            return self.loop(entry, frontier, scope, context)
        name = entry["id"]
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
        self.wire(frontier, call)
        scope.local.add(name)
        if "step" in entry and entry.get("on_false", "stop") == "stop":
            ok = self.if_node(f"{name}, continued?", "$json.output?.continue === true")
            self.wire([(call, 0)], ok)
            self.route_stop(self.stop_record(name), [(ok, 1)], context)
            return [(ok, 0)] + out
        return [(call, 0)] + out

    def loop(self, entry, frontier, scope, context):
        name, as_name = entry["id"], entry["as"]
        listing = self.set_node(f"{name}, list", [("items", expression(self.path(entry["for_each"], scope) + " ?? []"), "array")])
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
        rows = [(as_name, expression(f"$('{name}, loop').item.json"), "object")]
        record = f"{name}, record"
        self.kinds[name] = "for_each"
        end = self.entries(entry["do"], [(loop, 1)], inner, ("loop", record))
        rows += [(item["id"], expression(self.answer_of(item["id"], True)), "object") for item in entry["do"]]
        self.set_node(record, rows)
        self.wire(end, record)
        self.wire([(record, 0)], loop)
        collected = self.add(f"{name}, collected", "n8n-nodes-base.aggregate", 1, {"aggregate": "aggregateAllItemData", "destinationFieldName": "records", "options": {}})
        self.wire([(loop, 0)], collected)
        records = "($json.records ?? [])"
        keyed = "key" in entry
        if "collect" in entry:
            records = f"{records}.map((r) => r.{entry['collect']})"
        if keyed:
            key_head, *key_fields = entry["key"].split(".")
            key = "r." + key_head + "".join("?." + f for f in key_fields)
            pairs = f"($json.records ?? []).map((r) => [{key}, r.{entry['collect']}])" if "collect" in entry else f"($json.records ?? []).map((r) => [{key}, r])"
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
        # the schedule is saved switched off and the workflow is not active, as the hand export is (the README)
        schedule = self.add("Schedule", "n8n-nodes-base.scheduleTrigger", 1.2, {"rule": {"interval": [rule]}}, disabled=True)
        outputs.append((self.set_node("Trigger, schedule", [("trigger", "schedule", "string")]), schedule))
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
        if not stops:
            return "null"
        reads = [f"{self.answer_of(name, False)}?.stop ?? null" for name in stops]
        if len(reads) == 1:
            return reads[0]
        return ("(() => { const first = " + reads[0] + "; const second = " + reads[1] + "; const failed = (stop) => stop != null && !['ok', 'empty'].includes(stop.status); "
                "return failed(first) ? first : failed(second) ? second : first ?? second; })()")

    def finish(self, scope):
        ledger = self.doc["ledger"]
        stop = self.stop_expression()
        # the whole answer of the step that ledger.report names (GW22a, a step of report: the checker refuses any other name), and null
        # when the file has no ledger.report: the ledger step refuses a body that leaves the key out (pick_run_status wants stop and
        # report both, null when there is none)
        report = ", report: " + (self.path(ledger["report"], scope) if "report" in ledger else "null")
        body = ("{ call: 'finish_run', run_key: " + self.path(ledger["run_key"], scope) + ", workflow_name: " + js(self.name)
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
                           {"respondWith": "json", "responseBody": expression("JSON.stringify({ status: " + REFUSED_STATUS + ", reasons: $json.output?.reasons ?? [$json.error ?? 'the check gave no answer'] })"),
                            "options": {"responseCode": 403}})
        self.wire([(resume, 0)], accepted)
        self.wire([(resume, 1)], refused)
        self.wire([(refused, 0)], state)
        last = "$('Wait for approval').last().json"
        signed = self.set_node("Decide input, signed", [
            ("requests", expression(f"{after}?.output?.requests"), "array"),
            ("jwt_payload", expression("$('Check resume').last().json.output?.jwt_payload"), "object"),
            ("authorization", expression(f"{last}.headers.authorization ?? ('Bearer ' + (typeof {last}.body === 'string' ? JSON.parse({last}.body) : {last}.body).token)"), "string"),
            # GW26: a flow built from a workflow file sends all five decide keys on every path, as the hand graph and the Windmill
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

    def build(self):
        frontier = self.triggers()
        scope = Scope()
        self.noop("Report section")  # created first so that the stops of parts can name it, and wired below
        frontier = self.entries(self.doc["parts"], frontier, scope, ("parts", None))
        self.wire(frontier, "Report section")
        frontier = [("Report section", 0)]
        frontier = self.entries(self.doc["report"], frontier, scope, ("report", None))
        finish = self.finish(scope)
        self.wire(frontier, finish)
        ok = self.if_node("Finish run, continued?", "$json.output?.continue === true")
        self.wire([(finish, 0)], ok)
        self.end_run(self.stop_record("Finish run"), [(ok, 1)])
        onward = [(ok, 0)]
        stop = self.stop_expression()
        if stop != "null":
            # the ledger answers continue true for a finish_run that records `failed`, so a stop of parts or report ends the run here
            # (rules 3 and 5, GW5: the hand export ends at "Report not written", and no approval follows a stop)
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


def generate(doc, limits=None, max_body_bytes=MAX_BODY_BYTES):
    """The n8n export of a workflow file. Raises ValueError, with the reasons of the checker, for a file it refuses."""
    steps, tools = check_workflow.load_names()
    reasons = check_workflow.evaluate(doc, steps, tools)
    if reasons:
        raise ValueError("the workflow file is refused: " + "; ".join(reasons))
    if doc["workflow"].startswith("="):
        # the name is the webhook path, and n8n reads a parameter that starts with "=" as an expression
        raise ValueError(f"the workflow name {doc['workflow']!r} starts with '=', which n8n reads as an expression in the webhook path")
    return Builder(doc, limits or load_limits(), max_body_bytes).build()


def render(export):
    """The bytes of the export file: two-space indent, the key order of generate(), LF line ends, one final newline."""
    return (json.dumps(export, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the n8n export of a workflow file.")
    parser.add_argument("file")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    doc = json.loads(Path(args.file).read_bytes().decode("utf-8"))
    Path(args.out).write_bytes(render(generate(doc)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
