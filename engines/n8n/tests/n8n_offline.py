"""A small offline run of an n8n export, for the wiring test of the on-call workflow (#133). It is not n8n: it runs the nodes that
oncall.json uses (the two triggers, Set, If, Split Out, Aggregate, Loop Over Items, HTTP Request and MCP Client, and the NoOp and
Stop and Error that the generated export adds) in the order of
the connections, on one item list per node, and it evaluates every expression with `node`, as the export holds it.

The calls leave through two hooks, which the caller gives:

* `step(name, body)` for an HTTP Request to the runner (`.../steps/<name>`): returns the runner's answer (a dict with `output` and
  `continue`) or None when the runner gave no usable answer.
* `lite(tool, arguments)` for an MCP Client step: returns what Lite answered, as the object that the node holds in `content[0].text`.

What it does not do: n8n's own item pairing (`$('X').item` reads the last item of the node, and the pass of a loop is the caller's: the
generated export of #148 uses it, and test_generated_parity.py clears the nodes of a loop at each pass), a node that runs twice with different
data in one branch except the loop, retries, timeouts and `onError` (a hook answers None and the node's item is `{"error": ...}`).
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


class Run:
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
                    new[row["name"]] = self.expr(row["value"], item, prev)
                made.append(new)
            return [made]
        if kind == "if":
            test = p["conditions"]["conditions"][0]
            true, false = [], []
            for item in items:
                (true if self.expr(test["leftValue"], item, prev) is True else false).append(item)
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
                found.append({"content": [{"type": "text", "text": self.lite(p["tool"]["value"], arguments)}]})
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
