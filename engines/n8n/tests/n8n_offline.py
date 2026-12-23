"""A small offline run of an n8n export, for the wiring test of the on-call workflow (#133). It is not n8n: it runs the nodes that
oncall.json uses (the two triggers, Set, If, Split Out, Aggregate, Loop Over Items, HTTP Request and MCP Client, and the NoOp and
Stop and Error that the generated export adds) in the order of
the connections, on one item list per node, and it evaluates every expression with `node`, as the export holds it.

The calls leave through two hooks, which the caller gives:

* `step(name, body)` for an HTTP Request to the runner (`.../steps/<name>`): returns the runner's answer (a dict with `output` and
  `continue`) or None when the runner gave no usable answer.
* `lite(tool, arguments)` for an MCP Client step: returns the text that Lite answered, or an McpResult, which is the whole result of the
  node (a result with isError, content that is no list). The node holds that text in `content[0].text` as n8n 2.50.7 does: JSON text is
  parsed to its value, and other text stays a text (_parsed_text).

Set nodes check the type of each field as n8n 2.50 does (set_value): a value of the wrong type stops the run with SetTypeError.

What it does not do: n8n's own item pairing (`$('X').item` reads the last item of the node, and the pass of a loop is the caller's: the
generated export of #148 uses it, and PausableRun clears the nodes of a loop at each pass), a node that runs twice with different
data in one branch except the loop, retries and timeouts. It does `onError` for two cases only: a runner step whose hook answers None
gives the item `{"error": ...}`, and an MCP Client read whose hook raises McpFailed gives its input item with an `error`, or only the
`error` when `failed_node_passes_input` is false. It does not model what a failed MCP Client node outputs on a live n8n.
`$('X').first()`, `.last()` and `.all()` take no branch or run index: they read the last run of the node.

PausableRun holds a run at a Wait node and resumes it, so the approval wait of the morning check runs one answer at a time. An If
reads its first condition only, as "boolean is true".
"""
import json
import shutil
import subprocess
from pathlib import Path

NODE = shutil.which("node")

JS = r"""
const rl = require('readline').createInterface({ input: process.stdin });
rl.on('line', (line) => {
  const q = JSON.parse(line);
  let out;
  try {
    const sheet = (name) => {
      const d = q.nodes[name];
      if (!d) throw new Error('no node ' + name);
      const items = (d.items || []).map((j) => ({ json: j }));
      // `item` is the last item of the node, where n8n pairs it with the item of the node that reads: the item of the current
      // pass for a node of a loop, when the caller clears the nodes of the loop at the start of each pass
      return { isExecuted: !!d.executed,
               get item() { if (!d.executed) throw new Error('node ' + name + ' did not run'); return items[items.length - 1]; },
               first: () => { if (!d.executed) throw new Error('node ' + name + ' did not run'); return items[0]; },
               last: () => { if (!d.executed) throw new Error('node ' + name + ' did not run'); return items[items.length - 1]; },
               all: () => items };
    };
    // a fixed clock: the generated export reads $now for the run clock
    const now = { toUTC: () => ({ toFormat: () => q.now || '2026-01-01T00:00:00Z' }) };
    const f = new Function('$json', '$', '$execution', '$prevNode', '$now', 'return (' + q.expr + ');');
    const v = f(q.json, sheet, { id: q.execution_id, resumeUrl: q.resume_url || undefined }, { name: q.prev }, now);
    out = { value: v === undefined ? null : v };
  } catch (e) { out = { error: String(e).slice(0, 300) }; }
  process.stdout.write(JSON.stringify(out) + '\n');
});
"""


def _parsed_text(text):
    """`text` as n8n's MCP Client hands it on: the value of JSON text, or the text when it is not JSON. In n8n 2.50.7 that is
    `jsonParse(contentItem.text, ...)` in McpClient.node.js. Two things differ here, because json.loads is not JSON.parse: it takes NaN,
    Infinity and -Infinity, which JSON.parse refuses, and it keeps an integer above 2^53 exact, which JavaScript rounds."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


class McpResult(dict):
    """What a `lite` hook returns for the whole result of the MCP Client node, in place of the answer in content[0].text."""


class SetTypeError(RuntimeError):
    """The Set node refuses a value that is not of the type of its field: the run stops with this error, as n8n's does."""


def _js_number(value):
    """JavaScript's Number(value) for a value of JSON: a number, or None for NaN."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0
        try:
            number = float(text)
        except ValueError:
            return None
        if number in (float("inf"), float("-inf")) or number != number:
            return None  # not a case of the exports (JavaScript reads "Infinity" as a number, and "inf" and "nan" are not)
        return int(number) if number == int(number) else number
    if isinstance(value, list):
        return 0 if not value else _js_number(value[0]) if len(value) == 1 and not isinstance(value[0], (dict, list)) else None
    return None


def _js_text(value):
    """JavaScript's String(value) for a value of JSON."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "[object Object]"
    if isinstance(value, list):
        return ",".join("" if v is None else _js_text(v) for v in value)
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value)


def set_value(name, kind, value, version):
    """What n8n 2.50's Set node (n8n-nodes-base 2.50.7, v2/helpers/utils.js validateEntry, and n8n-workflow 2.50.6, type-validation.js,
    validateFieldType) makes of a value for a field of type `kind`, without strict mode: null stays null (version 3.2 and later), a
    string field takes JSON.stringify of an object and String() of anything else, a number, a boolean, an array and an object are parsed
    from the value when it is not of the type (a text of JSON for an array or an object), and a value that does not parse stops the
    run: "'<name>' expects a <type> but we got <value>". Only the five types that the generator writes are checked."""
    if version >= 3.2 and value is None:
        return None
    seen = f"'{value}'" if isinstance(value, str) else json.dumps(value)[:60]  # n8n's getValueDescription quotes a text
    wrong = SetTypeError(f"'{name}' expects a {kind} but we got {seen}")
    if kind == "string":
        return json.dumps(value, separators=(",", ":")) if isinstance(value, (dict, list)) else _js_text(value)
    if kind == "number":
        number = _js_number(value)
        if number is None:
            raise wrong
        return number
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if not (isinstance(value, str) and value.strip() == "") and _js_number(value) in (0, 1):
            return _js_number(value) == 1
        raise wrong
    if kind == "array":
        if isinstance(value, list):
            return value
        try:
            parsed = json.loads(_js_text(value))
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return parsed
        raise wrong
    if kind == "object":
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(_js_text(value))
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        raise wrong
    raise NotImplementedError(f"the offline Set check has no rule for the type {kind}")


class Evaluator:
    """One long `node` process that evaluates expressions, one line in and one line out."""

    def __init__(self):
        if NODE is None:
            raise RuntimeError("node is not on the PATH")
        self.proc = subprocess.Popen([NODE, "-e", JS], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def value(self, expression, json_item, nodes, prev, execution_id, now=None, resume_url=None):
        assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
        request = {"expr": expression[4:-3], "json": json_item, "nodes": nodes, "prev": prev, "execution_id": execution_id, "now": now, "resume_url": resume_url}
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()
        answer = json.loads(self.proc.stdout.readline())
        if "error" in answer:
            raise ValueError(f"{expression[:80]}: {answer['error']}")
        return answer["value"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()


class McpFailed(Exception):
    """What the `lite` hook raises for a read of an MCP Client node that fails to connect (the node's own error handling continues)."""


class Run:
    failed_node_passes_input = True  # what a failed MCP Client node outputs: its input item with an `error`, or only the `error`

    def __init__(self, workflow, step, lite, execution_id, max_nodes=2000, clock=None, resume_url=None):
        self.wf, self.step, self.lite, self.execution_id = workflow, step, lite, execution_id
        self.resume_url = resume_url  # `$execution.resumeUrl`, undefined when none
        self.clock = clock  # a function that gives `$now` as text (the fixed 2026-01-01T00:00:00Z when none)
        self.nodes = {n["name"]: n for n in workflow["nodes"]}
        self.seen = {n["name"]: {"items": [], "executed": False} for n in workflow["nodes"]}
        self.loops = {}
        self.order = []
        self.max_nodes = max_nodes
        self.ev = Evaluator()

    def expr(self, text, item, prev):
        if isinstance(text, str) and text.startswith("="):
            return self.ev.value(text, item, self.seen, prev, self.execution_id, self.clock() if self.clock else None, self.resume_url)
        return text

    def run(self, start="Settings", item=None):
        """`item` is what the trigger hands to the first node (the webhook's {body, ...}); the default is an empty item."""
        queue = [(start, [{} if item is None else item], "trigger")]
        try:
            while queue:
                name, items, prev = queue.pop(0)
                if len(self.order) > self.max_nodes:
                    raise RuntimeError("the run does not end")
                outputs = self.execute(self.nodes[name], items, prev)
                self.order.append(name)
                self.seen[name] = {"items": [i for o in outputs for i in o], "executed": True}
                for index, found in enumerate(outputs):
                    for target in (self.wf["connections"].get(name, {"main": []})["main"] + [[]] * 3)[index]:
                        if found:
                            queue.append((target["node"], found, name))
        finally:
            self.ev.close()
        return self.order

    def execute(self, node, items, prev):
        kind, p, name = node["type"].rsplit(".", 1)[-1], node["parameters"], node["name"]
        if kind in ("webhook", "scheduleTrigger", "noOp"):
            return [items]
        if kind == "stopAndError":
            # the run ends in an error here: the node has no way out, and `seen` shows that it ran
            return [items]
        if kind == "set":
            rows = p["assignments"]["assignments"]
            made = []
            for item in items:
                new = dict(item) if p.get("includeOtherFields") else {}
                for row in rows:
                    value = self.expr(row["value"], item, prev)
                    if row.get("type"):
                        try:
                            value = set_value(row["name"], row["type"], value, node.get("typeVersion", 3.4))
                        except SetTypeError:
                            if not p.get("options", {}).get("ignoreConversionErrors"):
                                raise
                    new[row["name"]] = value
                made.append(new)
            return [made]
        if kind == "if":
            test = p["conditions"]["conditions"][0]
            # "is true" is the condition of every If of the generated export
            passes = lambda v: v is True
            true, false = [], []
            for item in items:
                (true if passes(self.expr(test["leftValue"], item, prev)) else false).append(item)
            return [true, false]
        if kind == "splitOut":
            found = []
            for item in items:
                value = item
                for part in p["fieldToSplitOut"].split("."):
                    value = value[part]
                for element in value:
                    found.append(element if isinstance(element, dict) else {p["fieldToSplitOut"].split(".")[-1]: element})
            return [found]
        if kind == "aggregate":
            return [[{p["destinationFieldName"]: list(items)}]]
        if kind == "splitInBatches":
            return self.batches(name, items)
        if kind == "httpRequest":
            found = []
            for item in items:
                body = json.loads(self.expr(p["jsonBody"], item, prev))
                step = p["url"].rsplit("/", 1)[-1]
                answer = self.step(step, body)
                found.append(answer if answer is not None else {"error": "the runner gave no answer"})
            return [found]
        if kind == "mcpClient":
            found = []
            for item in items:
                arguments = self.expr(p["jsonInput"], item, prev)
                try:
                    answered = self.lite(p["tool"]["value"], arguments)
                except McpFailed:
                    # a read that fails to connect continues on error. Whether n8n then hands on the item that the node was given is
                    # not settled, so a run states it: the item with an error added, or only the error
                    found.append({**item, "error": "could not connect"} if self.failed_node_passes_input else {"error": "could not connect"})
                    continue
                # an McpResult is the whole result of the MCP Client (an isError result, content that is no list), any other answer is
                # the text that Lite sent
                if isinstance(answered, McpResult):
                    found.append(dict(answered))
                    continue
                found.append({"content": [{"type": "text", "text": _parsed_text(answered)}]})
            return [found]
        raise NotImplementedError(node["type"])

    def batches(self, name, items):
        state = self.loops.get(name)
        if state is None:
            state = self.loops[name] = {"waiting": list(items), "done": []}
        else:
            state["done"].extend(items)
        if state["waiting"]:
            return [[], [state["waiting"].pop(0)]]
        del self.loops[name]
        return [state["done"], []]


class PausableRun(Run):
    """Run that stops at a Wait node and goes on from it with the item that resumed it, one process of a run at a time. A Respond
    to Webhook node passes its items on. A node that runs again replaces what it held, as `$('X').last()` of n8n reads the last run."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.queue, self.waiting, self.closed = [], None, False

    def execute(self, node, items, prev):
        kind = node["type"].rsplit(".", 1)[-1]
        if kind == "wait":
            self.waiting = (node["name"], items, prev)
            return None
        if kind == "respondToWebhook":
            return [items]
        outputs = super().execute(node, items, prev)
        if kind == "splitInBatches" and outputs[1]:
            # a new pass of the loop: n8n pairs `$('X').item` with this pass, so a node of the loop that does not run in it reads as
            # not run, not as the answer of the pass before
            for inner in self.loop_body(node["name"]):
                self.seen[inner] = {"items": [], "executed": False}
        return outputs

    def loop_body(self, loop):
        found, todo = set(), [t["node"] for t in self.wf["connections"].get(loop, {"main": [[], []]})["main"][1]]
        while todo:
            name = todo.pop()
            if name == loop or name in found:
                continue
            found.add(name)
            todo.extend(t["node"] for output in self.wf["connections"].get(name, {"main": []})["main"] for t in output)
        return found

    def push(self, name, outputs):
        for index, found in enumerate(outputs):
            for target in (self.wf["connections"].get(name, {"main": []})["main"] + [[]] * 3)[index]:
                if found:
                    self.queue.append((target["node"], found, name))

    def pump(self):
        while self.queue and self.waiting is None:
            name, items, prev = self.queue.pop(0)
            if len(self.order) > self.max_nodes:
                raise RuntimeError("the run does not end")
            outputs = self.execute(self.nodes[name], items, prev)
            if outputs is None:
                return
            self.order.append(name)
            self.seen[name] = {"items": [i for o in outputs for i in o], "executed": True}
            self.push(name, outputs)
        if self.waiting is None:
            self.close()

    def start(self, name, items):
        self.queue.append((name, items, "trigger"))
        self.pump()

    def resume(self, ran_out, item):
        """The Wait node goes on: with its own items when the wait ran out, else with the webhook item `item`."""
        if self.waiting is None:
            return False
        name, items, _prev = self.waiting
        self.waiting = None
        out = items if ran_out else [item]
        self.order.append(name)
        self.seen[name] = {"items": out, "executed": True}
        self.push(name, [out])
        self.pump()
        return True

    def close(self):
        if not self.closed:
            self.closed = True
            self.ev.close()
