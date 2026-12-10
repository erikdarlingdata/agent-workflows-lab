"""Test of the trimmed form of a loop in `in` in the Windmill flow (#276).

    python engines/windmill/tests/test_trimmed_loop_flow.py

components/workflow-spec/tests/valid/path-in-trim.json gives steps the records of a loop cut down: {"path": <loop id>, "keep": [...],
"drop": [...]}. engines/windmill/workflow_flow.py builds that into the body expression of the step, and each case here evaluates that
expression in Node.js on records that cover each rule of components/workflow-spec/project_records.py, and requires the JSON text of
the result to equal the JSON text of project() on the same records, and the records of the state to be as they were. A plant makes
the JavaScript of the trim break one rule, and the same cases must then fail. The cases that run Node.js are skipped without node.
"""

import copy
import json
import re
import shutil
import subprocess
import unittest

from flow_support import JS_EVAL, ROOT, load, transforms

WINDMILL = ROOT / "engines" / "windmill"
BUILDER = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_the_trim")
PROJECT = load(ROOT / "components" / "workflow-spec" / "project_records.py", "project_records_for_the_trim").project
DOC = json.loads((ROOT / "components" / "workflow-spec" / "tests" / "valid" / "path-in-trim.json").read_text(encoding="utf-8"))

# Records of the loop `servers` (the steps keep srv and gate, and one also drops blocking.output.reports and srv.detail):
# gate before srv (the record's order, not keep's), a name that keep gives and the record lacks, a part that is a string or null,
# a record that is a string, null, a list, a number, an empty object.
SERVERS = [
    {"gate": {"ok": True}, "srv": {"server": "a", "detail": "d"}, "blocking": {"output": {"reports": [1, 2], "n": 2}}},
    {"srv": {"server": "b", "detail": "e", "kept": 1}},
    {"srv": {"server": "c"}, "blocking": {"output": "text"}, "gate": {"ok": False}},
    {"srv": {"server": "d"}, "blocking": None, "extra": 1},
    {"srv": "plain", "blocking": {"output": None}},
    "skipped",
    None,
    [1, {"srv": 2}],
    7,
    {},
]
# Records of the loop `investigations`, which the steps drop four paths from, two of them nested under output.
INVESTIGATIONS = [
    {"f": {"id": "a", "data": {"n": 1}, "investigate": "q", "title": "t"},
     "investigation": {"output": {"tool_data": {"big": [1, 2, 3]}, "answer": "x", "more": {"tool_data": 1}}, "status": "ok"},
     "check_input": {"output": {"number_check_input": {"v": 1}, "other": 2}}, "number_check": {"output": 1}},
    {"f": {"id": "b"}, "investigation": None, "check_input": {"output": "text"}},
    {"investigation": {"output": None, "status": "error"}, "f": "text", "check_input": None},
    {"investigation": {"status": "ok"}, "check_input": {"output": {}}, "f": {"investigate": None, "data": None}},
    {"investigation": {"output": {"tool_data": None}}, "z": {"tool_data": 1}},
    "skipped",
    None,
    7,
    [],
]
# What the loop answers when it did not run, or something that is not a list of records: as it is.
NOT_LISTS = [None, "text", 5, {"a": {"b": 1}}, True]
LEAVE_OUT = object()
LOOPS = {"servers": SERVERS, "investigations": INVESTIGATIONS}


def trimmed_entries(doc):
    """(step id, key of the body, the trimmed form) for each key of an `in` of the file that is the trimmed form of a loop."""
    found = []
    for e in doc["parts"] + doc["report"]:
        if isinstance(e.get("in"), dict):
            found += [(e["id"], key, v) for key, v in e["in"].items() if isinstance(v, dict) and "path" in v]
    return found


def walk(ms):
    for m in ms:
        yield m
        v = m["value"]
        if v["type"] == "branchone":
            yield from walk([x for b in v["branches"] for x in b["modules"]] + v["default"])
        yield from walk(v.get("modules", []))


def body_of(flow, mid):
    return next(m for m in walk(flow["value"]["modules"]) if m["id"] == mid)["value"]["input_transforms"]["body"]["expr"]


def record_sets():
    sets = {}
    for name in LOOPS:
        sets[name] = [(f"{name} of one record {i}", [r]) for i, r in enumerate(LOOPS[name])]
        sets[name] += [(f"{name} all records", LOOPS[name]), (f"{name} reversed", LOOPS[name][::-1])]
        sets[name] += [(f"{name} not a list {i}", v) for i, v in enumerate(NOT_LISTS)]
    return sets


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class TrimmedLoopCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        cls.flow = BUILDER.build(DOC)

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def evaluate(self, expr, results):
        """The body expression and the state afterwards: the body is read first, then the state, so a body that changed the state shows."""
        self.node.stdin.write(json.dumps({"expr": "({ out: " + expr + ", state: results })", "results": results, "flow_input": {}}) + "\n")
        self.node.stdin.flush()
        answer = json.loads(self.node.stdout.readline())
        if "threw" in answer:
            raise RuntimeError(answer["threw"])
        return answer["value"]

    def where(self, mid, key):
        """The path the built body of the step reads the records of `key` from (a loop that a stop leaves in a nest is read there)."""
        found = re.search(rf"\b{key}: {re.escape(BUILDER.TRIM_HEAD)}\(([^,]+),", body_of(self.flow, mid))
        return found.group(1).replace("?.", ".").split(".")[1:]

    def state(self, mid, given):
        """The results that the body of the step reads: each trimmed key of it read from its own place, with the records of `given`
        (key -> records) or else the records of its loop. A key that `given` maps to LEAVE_OUT is not in the state."""
        results = {"build": {}, "window": {"output": {"run_key": "k"}}, "history": {}}
        for step, key, form in trimmed_entries(DOC):
            if step != mid or given.get(key) is LEAVE_OUT:
                continue
            parts = self.where(mid, key)
            at = results
            for part in parts[:-1]:
                at = at.setdefault(part, {})
            at[parts[-1]] = copy.deepcopy(given.get(key, LOOPS[form["path"]]))
        return results

    def problems(self, head=None):
        """The cases that the trim of the built bodies fails, as texts. `head` is the JavaScript of the trim in its place (a plant)."""
        problems = []
        sets = record_sets()
        for mid, key, form in trimmed_entries(DOC):
            expr = body_of(self.flow, mid)
            if head is not None:
                expr = expr.replace(BUILDER.TRIM_HEAD, head)
            for name, records in sets[form["path"]]:
                label = f"{mid}.{key}: {name}"
                try:
                    answer = self.evaluate(expr, self.state(mid, {key: records}))
                except RuntimeError as threw:
                    problems.append(f"{label}: threw {str(threw)[:80]}")
                    continue
                want = PROJECT(copy.deepcopy(records), form.get("keep"), form.get("drop"))
                if json.dumps(answer["out"].get(key)) != json.dumps(want):
                    problems.append(f"{label}: gave {json.dumps(answer['out'].get(key))[:120]}, project gives {json.dumps(want)[:120]}")
                kept = answer["state"]
                for part in self.where(mid, key):
                    kept = kept[part]
                if json.dumps(kept) != json.dumps(records):
                    problems.append(f"{label}: the state's records were changed")
        return problems

    def test_the_trim_of_each_step_of_the_file_equals_project_on_every_set_of_records(self):
        self.assertEqual(len(trimmed_entries(DOC)), 4)
        self.assertEqual(self.problems(), [])

    def test_a_nested_drop_keeps_the_other_keys_of_investigation_output(self):
        want = {"answer": "x", "more": {"tool_data": 1}}
        entry = INVESTIGATIONS[0]
        expr = body_of(self.flow, "approvals")
        answer = self.evaluate(expr, self.state("approvals", {"investigations": [entry]}))
        record = answer["out"]["investigations"][0]
        self.assertEqual(record["investigation"]["output"], want)
        self.assertEqual(record["investigation"]["status"], "ok")
        self.assertNotIn("data", record["f"])
        self.assertEqual(record["f"]["title"], "t")
        self.assertEqual(record["check_input"]["output"], {"other": 2})

    def test_every_expression_of_the_built_flow_is_a_plain_path_or_the_fixed_trim(self):
        exprs = [(m["id"], t["expr"]) for m in walk(self.flow["value"]["modules"]) for t in transforms(m).values() if t["type"] == "javascript"]
        self.assertEqual([(mid, p) for mid, expr in exprs for p in BUILDER.plain_problems(expr)], [])
        self.assertEqual(sorted(mid for mid, expr in exprs if BUILDER.TRIM_HEAD in expr), ["approvals", "history", "write"])

    def test_the_path_rule_refuses_code_where_the_trim_takes_constants(self):
        head = BUILDER.TRIM_HEAD
        for expr in [f"({{ a: {head}(results.x, null, []) }})", f"({{ a: {head}(results.x, [\"k\"], [[\"a\", \"b\"]]) }})"]:
            self.assertEqual(BUILDER.plain_problems(expr), [], expr[-80:])
        for expr in [f"({{ a: {head}(results.x, (() => 1)(), []) }})", f"({{ a: {head}(results.x, null, [(() => 1)()]) }})",
                     f"({{ a: {head}(results.x.y, null, []) }})", f"({{ a: {head}(results.x, null, [[\"a\", 1]]) }})",
                     f"({{ a: {head.replace('Array.isArray(r)', 'true')}(results.x, null, []) }})"]:
            self.assertNotEqual(BUILDER.plain_problems(expr), [], expr[-80:])

    def test_a_map_value_that_is_neither_a_constant_nor_a_path_nor_a_trim_still_raises(self):
        for value in [{"a": 1}, {"value": {"x": 1}}, {"value": [1]}, {}]:
            doc = copy.deepcopy(DOC)
            next(e for e in doc["parts"] if e["id"] == "build")["in"]["servers"] = value
            with self.assertRaises(ValueError, msg=str(value)):
                BUILDER.build(doc)

    def test_the_trim_reads_a_loop_that_did_not_run_as_null(self):
        expr = body_of(self.flow, "history")
        answer = self.evaluate(expr, self.state("history", {"investigations": None, "servers": None}))
        self.assertIsNone(answer["out"]["servers"])
        self.assertIsNone(answer["out"]["investigations"])
        answer = self.evaluate(expr, self.state("history", {"servers": LEAVE_OUT}))
        self.assertNotIn("servers", answer["out"])

    # Each plant breaks one rule in the JavaScript of the trim (old text, new text, the rule). Every plant must fail a case.
    PLANTS = [
        ("a value that is not a list is as it is", "return Array.isArray(r) ? r.map(", "return r !== null ? r.map("),
        ("a record that is not an object is as it is", "if (!obj(o)) return o; ", "if (o === null) return o; "),
        ("the order of the records is kept", "return Array.isArray(r) ? r.map(", "return Array.isArray(r) ? [...r].reverse().map("),
        ("keep filters the keys of the record in its order", "Object.entries(o).filter(([x]) => k.includes(x))",
         "k.filter((x) => Object.prototype.hasOwnProperty.call(o, x)).map((x) => [x, o[x]])"),
        ("keep never adds a key", "Object.entries(o).filter(([x]) => k.includes(x))", "k.map((x) => [x, o[x]])"),
        ("keep given is applied", "k === null ? o :", "true ? o :"),
        ("drop is applied", "for (const p of d) c = cut(c, p);", "for (const p of []) c = cut(c, p);"),
        ("drop removes the last part of the path", "if (p.length === 1) return", "if (p.length === 2) return"),
        ("the siblings of the removed key stay", "Object.fromEntries(Object.entries(v).map(([x, y]) => [x, x === p[0] ? inner : y]))",
         "{ [p[0]]: inner }"),
        ("a missing part changes nothing", "if (!obj(v) || !Object.prototype.hasOwnProperty.call(v, p[0])) return v;",
         "if (!obj(v)) return v; if (!Object.prototype.hasOwnProperty.call(v, p[0])) return {};"),
        ("a part that is not an object changes nothing", "if (!obj(v) || !Object.prototype.hasOwnProperty.call(v, p[0])) return v;",
         "if (!obj(v)) return {}; if (!Object.prototype.hasOwnProperty.call(v, p[0])) return v;"),
        ("the last part is removed in a copy", "return Object.fromEntries(Object.entries(v).filter(([x]) => x !== p[0]));",
         "delete v[p[0]]; return v;"),
        ("each object on the way is copied", "return inner === v[p[0]] ? v : Object.fromEntries(Object.entries(v).map(([x, y]) => [x, x === p[0] ? inner : y]));",
         "v[p[0]] = inner; return v;"),
    ]

    def test_each_rule_broken_in_the_trim_fails_a_case(self):
        for rule, old, new in self.PLANTS:
            self.assertEqual(BUILDER.TRIM_HEAD.count(old), 1, rule)
            self.assertNotEqual(self.problems(BUILDER.TRIM_HEAD.replace(old, new)), [], rule)


if __name__ == "__main__":
    unittest.main()
