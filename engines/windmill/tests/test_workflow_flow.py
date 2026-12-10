"""Test of the Windmill flow that engines/windmill/workflow_flow.py builds from a workflow file (part 6a of #148).

    python engines/windmill/tests/test_workflow_flow.py

The built flow of workflows/morning-check.json is checked against the shapes of #148 section 4 and the rulings GW13 to GW16, one
rule each: a module for every id of the file, continue_on_error on every call, the path rule for every value, the loop that does not
stop at an item, the wait of the README, and a stop that reaches `report`. `push.py --workflow <file> --print` gives the same flow.
Each rule is a function that lists problems, and a named case plants one defect and fails when the rule does not list it. One smoke
case runs the built flow to its end here, in Node.js and the scripts, with a fake runner. Windmill is not started. Standard library
only, and the cases that run Node.js are skipped without node.
"""

import copy
import io
import json
import shutil
import subprocess
import unittest

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, inline_file, load, transforms

WINDMILL = ROOT / "engines" / "windmill"
BUILDER = load(WINDMILL / "workflow_flow.py", "workflow_flow")
PUSH = load(WINDMILL / "push.py", "push_for_workflow")
WORKFLOW_FILE = ROOT / "workflows" / "morning-check.json"
DOC = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
SIGNED = {"token": "aaa.bbb.ccc"}


# ---- reading a flow
def children(m):
    v = m["value"]
    if v["type"] == "branchone":
        return [x for b in v["branches"] for x in b["modules"]] + v["default"]
    return v.get("modules", [])


def walk(ms):
    for m in ms:
        yield m
        yield from walk(children(m))


def script_of(m):
    return inline_file(m)


def ids_of(flow):
    return {m["id"] for m in walk(flow["value"]["modules"])}


def doc_entries(doc):
    """Every entry of the file, with the entries of each do list."""
    def inner(entries):
        for e in entries:
            yield e
            yield from inner(e.get("do", []))
    return list(inner(doc["parts"] + doc["report"] + doc.get("approval", {}).get("then", [])))


def contains(ms, mid):
    return any(m["id"] == mid for m in walk(ms))


# ---- the rules. Each gives a list of problems, empty when the flow keeps the rule.
def module_problems(flow, doc):
    have = ids_of(flow)
    return [f"{e['id']}: the file has this id and the flow has no module of it" for e in doc_entries(doc) if e["id"] not in have]


def call_problems(flow, doc):
    problems, tries = [], {e["id"]: e.get("tries", 1) for e in doc_entries(doc)}
    for m in walk(flow["value"]["modules"]):
        if script_of(m) not in ("runner_step.py", "lite_call.py"):
            continue
        if m.get("continue_on_error") is not True:
            problems.append(f"{m['id']}: a call with no continue_on_error")
        n = tries.get(m["id"], 1)
        retry = m.get("retry", {}).get("constant", {}).get("attempts")
        raises = transforms(m).get("raise_when_unreachable", {}).get("value")
        if n > 1 and (retry != n - 1 or raises is not True):
            problems.append(f"{m['id']}: tries {n} needs {n - 1} retries and a raise when the runner gave no answer")
        if n == 1 and retry is not None:
            problems.append(f"{m['id']}: a retry that the file does not ask for")
    return problems


def transform_problems(flow):
    problems = []
    for m in walk(flow["value"]["modules"]):
        v = m["value"]
        for name, t in transforms(m).items():
            if t["type"] == "javascript":
                problems += [f"{m['id']}.{name}: {p}" for p in BUILDER.plain_problems(t["expr"])]
        if v["type"] == "branchone":
            problems += [f"{m['id']} branch: {p}" for b in v["branches"] for p in BUILDER.branch_problems(b["expr"])]
        if v["type"] == "forloopflow":
            problems += [f"{m['id']} iterator: {p}" for p in BUILDER.plain_problems(v["iterator"]["expr"])]
        if "stop_after_if" in m and m["stop_after_if"]["expr"] != BUILDER.STOP_AFTER_IF:
            problems.append(f"{m['id']}: stop_after_if is not the fixed template")
        retry_if = m.get("retry", {}).get("retry_if")
        if retry_if and retry_if["expr"] != BUILDER.RETRY_IF:
            problems.append(f"{m['id']}: retry_if is not the fixed template")
    return problems


def arm_ends_in_record(ms):
    if not ms:
        return False
    last = ms[-1]
    if last["value"]["type"] == "branchone":
        return all(arm_ends_in_record(a) for a in [b["modules"] for b in last["value"]["branches"]] + [last["value"]["default"]])
    return script_of(last) == "loop_record.py"


def loop_problems(flow):
    problems = []
    for m in walk(flow["value"]["modules"]):
        v = m["value"]
        if v["type"] == "forloopflow":
            if v.get("skip_failures") is not False or v.get("parallel") is not False:
                problems.append(f"{m['id']}: a loop that stops at an item or runs items in parallel")
            if not arm_ends_in_record(v["modules"]):
                problems.append(f"{m['id']}: an arm of an item that does not end in a record")
    return problems


def wait_problems(flow):
    """The suspend loop of the README: wait_for_approval (suspended, retried only when the runner gave no answer), answer,
    check_resume, wait_end (ends the loop on resumed or deadline_passed)."""
    loops = [m for m in walk(flow["value"]["modules"]) if m["value"]["type"] == "whileloopflow"]
    if len(loops) != 1:
        return [f"{len(loops)} while loops, and the approval wait is one"]
    mods = {m["id"]: m for m in loops[0]["value"]["modules"]}
    problems = []
    if [m["id"] for m in loops[0]["value"]["modules"]] != ["wait_for_approval", "answer", "check_resume", "wait_end"]:
        return ["the loop is not wait_for_approval, answer, check_resume, wait_end"]
    wait = mods["wait_for_approval"]
    if script_of(wait) != "wait_step.py" or wait.get("suspend", {}).get("required_events") != 1 \
            or wait["suspend"].get("continue_on_disapprove_timeout") is not True or not isinstance(wait["suspend"].get("timeout"), int):
        problems.append("wait_for_approval is not a suspended wait_step.py that goes on at the timeout")
    if wait.get("retry", {}).get("retry_if", {}).get("expr") != BUILDER.RETRY_IF:
        problems.append("wait_for_approval does not retry only when the runner gave no answer")
    end = mods["wait_end"]
    if end.get("stop_after_if", {}).get("expr") != BUILDER.STOP_AFTER_IF or end["stop_after_if"].get("skip_if_stopped") is not False:
        problems.append("wait_end does not end the loop on resumed or deadline_passed")
    if loops[0]["value"].get("skip_failures") is not False:
        problems.append("the wait loop skips failures")
    return problems


def stop_problems(flow, report_first):
    """A stop after start_run must reach `report`: a list further up holds the first report module after the nest. A stop
    before start_run raises for a failure."""
    problems = []

    def go(ms, trail):
        for i, m in enumerate(ms):
            here = trail + [(ms, i)]
            v = m["value"]
            if v["type"] == "branchone":
                for stop in (x for x in v["default"] if script_of(x) == "stop_record.py"):
                    raises = transforms(stop)["raise_when_failed"]["value"]
                    before_start = any(contains(b["modules"], "start_run") for b in v["branches"])
                    if before_start and raises is not True:
                        problems.append(f"{m['id']}: a stop before start_run must end the run")
                    if not before_start and not raises and not any(any(x["id"] == report_first for x in lst) for lst, _ in here):
                        problems.append(f"{m['id']}: a stop that does not reach report")
            go(children(m), here)
    go(flow["value"]["modules"], [])
    return problems


def finish_problems(flow):
    """finish_run comes after the report and gets the one stop, and a failed stop raises after it."""
    top = [m for m in walk(flow["value"]["modules"]) if m["id"] == "finish_run"]
    if len(top) != 1:
        return ["no single finish_run"]
    body = transforms(top[0])["body"]["expr"]
    problems = []
    if "stop: results.run_stop?.stop" not in body or "report: results.run_stop?.report" not in body:
        problems.append("finish_run does not get the stop and the report of run_stop")
    if not contains(flow["value"]["modules"], "run_failed_stop"):
        problems.append("a stop that failed does not end the run after finish_run")
    return problems


def print_problems(printed, flow):
    return [] if json.loads(printed) == flow else ["--print is not the flow that build() gives"]


def all_problems(flow, doc, report_first):
    return (module_problems(flow, doc) + call_problems(flow, doc) + transform_problems(flow) + loop_problems(flow)
            + wait_problems(flow) + stop_problems(flow, report_first) + finish_problems(flow))


def printed_flow():
    out = io.StringIO()
    code = PUSH.main(["push", "--workflow", str(WORKFLOW_FILE), "--print"], out)
    return code, out.getvalue()


def stop_doc():
    """The file with a stop (on_false stop) at `listed`, so that the nest and the exports are built."""
    doc = copy.deepcopy(DOC)
    next(e for e in doc["parts"] if e["id"] == "listed").pop("on_false")
    return doc


def find(flow, mid):
    return next(m for m in walk(flow["value"]["modules"]) if m["id"] == mid)


def remove(flow, mid):
    """Takes the module out of the list that holds it."""
    def lists(ms):
        yield ms
        for m in ms:
            v = m["value"]
            for sub in ([b["modules"] for b in v["branches"]] + [v["default"]] if v["type"] == "branchone" else [v.get("modules", [])]):
                yield from lists(sub)
    for ms in lists(flow["value"]["modules"]):
        ms[:] = [m for m in ms if m["id"] != mid]


class Smoke(Walk):
    """The walk of flow_support, with the while loop, continue_on_error, and the scripts of this flow. A runner step gives the
    answer of `answers` (a dict of step names, the rest answer ok) and is kept as (step, body)."""

    def __init__(self, node, answers):
        super().__init__(node, None)
        self.answers, self.calls = answers, []

    def module(self, m, results, flow_input):
        v = m["value"]
        if v["type"] == "whileloopflow":
            rounds, inner = [], dict(results)
            for _ in range(4):
                rounds.append(self.modules(v["modules"], inner, flow_input))
                last = v["modules"][-1]
                done = self.js(last["id"], f"((result) => {last['stop_after_if']['expr']})(results.result)", {"result": rounds[-1]}, {})
                if done is True:
                    break
            return rounds
        if v["type"] != "rawscript":
            return super().module(m, results, flow_input)
        given = {}
        for k, t in transforms(m).items():
            expr = t.get("expr", "").replace("resume", json.dumps(SIGNED)) if m["id"] == "answer" else t.get("expr")
            given[k] = self.js(m["id"], expr, results, flow_input) if t["type"] == "javascript" else t["value"]
        file = script_of(m)
        try:
            return self.script(m, file, given)
        except Stopped:
            raise
        except Exception as problem:
            if m.get("continue_on_error") is True:
                return {"error": {"message": str(problem)}}
            raise

    def script(self, m, file, given):
        if file == "set_fields.py":
            return given["value"]
        if file == "engine_run.py":
            return {"execution_id": "abc", "resume_url": "http://wm/resume", "run_key": "windmill:abc", "run_at": "2026-12-05T06:00:00Z"}
        if file == "runner_step.py":
            self.calls.append((given["step"], given["body"]))
            answer = self.answers.get(given["step"], {"status": "ok", "continue": True, "output": {}})
            return answer(given["body"]) if callable(answer) else answer
        if file == "lite_call.py":
            return {"content": [{"text": {}}]}
        if file == "wait_step.py":
            return {"requests": [{"request": {"request_id": "r1"}}], "resume_url": "http://wm/resume/1", "wait_until": "2999-01-01T00:00:00Z"}
        if file == "stop_run.py":
            raise Stopped(given["message"])
        return load(FLOW_DIR / file, file[:-3]).main(**given)


def ok(**output):
    return {"status": "ok", "continue": True, "output": output}


ANSWERS = {
    "morning-check-run-window": ok(window_end="2026-12-05T06:00:00Z", window_hours=24, expected_collectors=["c1"], ledger_run_key="k",
                                   run_key="k", rerun=None),
    "morning-check-list-servers": ok(servers=[{"server": "lab-a", "display_name": "A"}],
                                     rows=[{"server": "lab-a", "display_name": "A", "collector": "c1"}]),
    "morning-check-lite-to-gate": ok(gate_input={}),
    "morning-check-build-findings": ok(findings=[{"id": "f1", "investigate": {}}]),
    "morning-check-check-input": ok(number_check_input={}),
    "morning-check-variants-input": ok(variants_inputs=[{"finding_id": "f1"}]),
    "morning-check-build-approvals": ok(requests=[{"request": {"request_id": "r1"}}], wait_until="2999-01-01T00:00:00Z"),
    "approval-check-resume": ok(resume=True, jwt_payload={"sub": "x"}, status="ok", reasons=[]),
    "morning-check-approval-decide": ok(approved=[{"id": "r1"}]),
}


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class SmokeCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def run_flow(self, flow, answers):
        walk = Smoke(self.node, dict(ANSWERS, **answers))
        walk.modules(flow["value"]["modules"], {}, {"window_end": None, "window_hours": None, "rerun": None, "trigger": "manual"})
        return walk

    def test_the_built_flow_runs_to_its_end_on_the_success_path(self):
        walk = self.run_flow(BUILDER.build(DOC), {})
        steps = [s for s, _ in walk.calls]
        self.assertEqual(steps[0], "morning-check-run-window")
        ledger = [b for s, b in walk.calls if s == "run-ledger"]
        self.assertEqual([b["call"] for b in ledger], ["start_run", "finish_run"])
        self.assertEqual(ledger[0]["run_key"], "k")
        self.assertIsNone(ledger[1]["stop"])
        self.assertEqual(ledger[1]["report"]["status"], "ok")
        self.assertLess(steps.index("morning-check-write-report-with-ledger"), len(steps) - steps[::-1].index("run-ledger") - 1)
        self.assertEqual(steps[-2:], ["fix-test", "morning-check-write-report"])
        fixes = walk.calls[-1][1]
        self.assertEqual((fixes["mode"], fixes["resume_url"]), ("fixes", "http://wm/resume/1"))
        self.assertEqual(fixes["decide"]["output"]["approved"], [{"id": "r1"}])

    def test_a_stop_before_start_run_ends_the_run_with_no_ledger_call(self):
        flow = BUILDER.build(DOC)
        empty = {"morning-check-run-window": {"status": "empty", "continue": False, "output": {"outcome": "no_window"}}}
        walk = Smoke(self.node, dict(ANSWERS, **empty))
        walk.modules(flow["value"]["modules"], {}, {})
        self.assertEqual([s for s, _ in walk.calls], ["morning-check-run-window"])
        failed = {"morning-check-run-window": {"status": "error", "continue": False}}
        with self.assertRaisesRegex(RuntimeError, "stopped the run with status error"):
            Smoke(self.node, dict(ANSWERS, **failed)).modules(flow["value"]["modules"], {}, {})

    def test_a_stop_in_parts_reaches_report_and_finish_run_and_then_fails_the_run(self):
        flow = BUILDER.build(stop_doc())
        listed = {"morning-check-list-servers": {"status": "error", "continue": False}}
        walk = Smoke(self.node, dict(ANSWERS, **listed))
        with self.assertRaisesRegex(Stopped, "listed stopped the run with status error"):
            walk.modules(flow["value"]["modules"], {}, {})
        steps = [s for s, _ in walk.calls]
        self.assertIn("morning-check-write-report-with-ledger", steps)
        self.assertEqual(steps[-1], "run-ledger")
        self.assertEqual(walk.calls[-1][1]["stop"], {"step": "listed", "status": "error", "outcome": None})
        self.assertNotIn("morning-check-build-findings", steps)


class RuleCases(unittest.TestCase):
    FLOW = BUILDER.build(DOC)
    REPORT = DOC["report"][0]["id"]

    def test_the_built_flow_of_the_morning_check_has_no_problem(self):
        self.assertEqual(all_problems(self.FLOW, DOC, self.REPORT), [])

    def test_a_stop_in_parts_builds_a_flow_with_no_problem(self):
        self.assertEqual(all_problems(BUILDER.build(stop_doc()), stop_doc(), self.REPORT), [])

    def test_every_id_of_the_file_has_a_module_and_the_table_of_ids(self):
        self.assertEqual(module_problems(self.FLOW, DOC), [])
        self.assertEqual({e["id"] for e in doc_entries(DOC)} - ids_of(self.FLOW), set())

    def test_the_wait_and_the_loops_have_the_shapes_of_the_readme(self):
        self.assertEqual(wait_problems(self.FLOW), [])
        self.assertEqual(loop_problems(self.FLOW), [])
        kinds = [m["value"]["type"] for m in walk(self.FLOW["value"]["modules"]) if m["value"]["type"].endswith("loopflow")]
        self.assertEqual(sorted(kinds), ["forloopflow"] * 5 + ["whileloopflow"])

    def test_print_gives_the_flow_that_build_gives(self):
        code, printed = printed_flow()
        self.assertEqual(code, 0)
        self.assertEqual(print_problems(printed, self.FLOW), [])
        self.assertEqual(json.loads(printed), BUILDER.build(DOC))

    def test_push_puts_the_built_flow_in_place_of_the_hand_flow_and_keeps_the_hand_flow_by_default(self):
        built = dict(PUSH.flows(WORKFLOW_FILE))
        hand = dict(PUSH.flows())
        self.assertEqual(set(built), set(hand))
        self.assertEqual(built["f/lab/morning_check"]["value"], PUSH.resolve_inline(self.FLOW, FLOW_DIR)["value"])
        self.assertNotEqual(built["f/lab/morning_check"]["value"], hand["f/lab/morning_check"]["value"])
        hand_file = json.loads((FLOW_DIR / "flow.json").read_text(encoding="utf-8"))
        self.assertEqual(hand["f/lab/morning_check"]["value"], PUSH.resolve_inline(hand_file, FLOW_DIR)["value"])
        out = io.StringIO()
        self.assertEqual(PUSH.main(["push", "--workflow", str(WORKFLOW_FILE), "--dry-run"], out), 0)
        self.assertIn("flow     f/lab/morning_check (", out.getvalue())

    def test_print_with_no_workflow_file_pushes_and_prints_nothing(self):
        out = io.StringIO()
        self.assertEqual(PUSH.main(["push", "--print"], out), 2)
        self.assertIn("--print needs --workflow", out.getvalue())

    # ---- the path rule, once
    PLAIN = ["results.a?.b", "results.a", "flow_input.window_end", "flow_input.iter.value", "flow_input.iter.value?.finding_id",
             "resume", "({})", '({ a: results.x?.y, b: flow_input.k, c: true, d: "text", e: null, f: 3 })', BUILDER.NOW]
    NOT_PLAIN = ["results.a.b", "results.a?.b.c", "results.a?.b.map((x) => x)", "results.a?.b ?? null", "results.a?.[0]", "flow_input.iter",
                 "(() => 1)()", "results.a?.b + 1", "({ a: results.x ?? 1 })", "({ a: (() => 1)() })", "({ a: results.x?.y, })",
                 "({ ...results.x })", "`${results.a}`", "results.a?.b === true", "Date.now()", "results.a, results.b", "",
                 "({ a: results.x.y })", "({ 1a: results.x })"]

    def test_the_path_rule_accepts_plain_paths_and_object_literals_of_them(self):
        for expr in self.PLAIN:
            self.assertEqual(BUILDER.plain_problems(expr), [], expr)

    def test_the_path_rule_refuses_code(self):
        for expr in self.NOT_PLAIN:
            self.assertNotEqual(BUILDER.plain_problems(expr), [], expr)

    def test_the_branch_rule_takes_only_a_plain_path_compared_to_true(self):
        for expr in ["results.a?.continue === true", "results.run_stop?.failed === true"]:
            self.assertEqual(BUILDER.branch_problems(expr), [], expr)
        for expr in ["results.a?.continue", "results.a?.continue == true", "results.a?.continue === true && results.b?.c === true",
                     "results.a.continue === true", "Array.isArray(results.a)"]:
            self.assertNotEqual(BUILDER.branch_problems(expr), [], expr)

    def test_a_loop_in_a_stopped_item_and_a_stop_before_a_when_are_refused_by_the_builder(self):
        doc = copy.deepcopy(DOC)
        next(e for e in doc["parts"] if e["id"] == "variants_input").pop("on_false")
        doc["parts"][doc["parts"].index(next(e for e in doc["parts"] if e["id"] == "variants_input"))]["when"] = "build"
        with self.assertRaisesRegex(ValueError, "on_false go_on"):
            BUILDER.build(doc)
        doc = copy.deepcopy(DOC)
        doc["parts"][1]["id"] = "decide"
        with self.assertRaises(ValueError):
            BUILDER.build(doc)

    # ---- the plants: one defect each, and the case that must see it
    def planted(self, mutate, rule, doc=DOC, report=None):
        flow = BUILDER.build(doc)
        mutate(flow)
        return rule(flow)

    def test_plant_a_missing_module_is_caught_by_the_module_rule(self):
        self.assertTrue(self.planted(lambda f: remove(f, "gate"), lambda f: module_problems(f, DOC)))

    def test_plant_a_call_with_no_continue_on_error_is_caught_by_the_call_rule(self):
        self.assertTrue(self.planted(lambda f: find(f, "blocking").pop("continue_on_error"), lambda f: call_problems(f, DOC)))

    def test_plant_a_write_with_no_retry_is_caught_by_the_call_rule(self):
        self.assertTrue(self.planted(lambda f: find(f, "write").pop("retry"), lambda f: call_problems(f, DOC)))

    def test_plant_a_javascript_body_is_caught_by_the_path_rule(self):
        def code(flow):
            transforms(find(flow, "build"))["body"]["expr"] = "results.listed?.output?.servers.map((s) => s.server)"
        self.assertTrue(self.planted(code, transform_problems))

    def test_plant_a_default_in_a_body_is_caught_by_the_path_rule(self):
        def default(flow):
            transforms(find(flow, "window"))["body"]["expr"] = "({ window_end: flow_input.window_end ?? null })"
        self.assertTrue(self.planted(default, transform_problems))

    def test_plant_a_loop_that_stops_at_an_item_is_caught_by_the_loop_rule(self):
        def stops(flow):
            find(flow, "servers_loop")["value"]["skip_failures"] = True
        self.assertTrue(self.planted(stops, loop_problems))

    def test_plant_an_arm_with_no_record_is_caught_by_the_loop_rule(self):
        def no_record(flow):
            loop = find(flow, "investigations_loop")["value"]
            loop["modules"][-1]["value"]["default"] = []
        self.assertTrue(self.planted(no_record, loop_problems))

    def test_plant_a_wait_with_no_suspend_is_caught_by_the_wait_rule(self):
        self.assertTrue(self.planted(lambda f: find(f, "wait_for_approval").pop("suspend"), wait_problems))

    def test_plant_a_wait_that_never_ends_is_caught_by_the_wait_rule(self):
        self.assertTrue(self.planted(lambda f: find(f, "wait_end").pop("stop_after_if"), wait_problems))

    def test_plant_a_stop_that_skips_the_report_is_caught_by_the_stop_rule(self):
        def skip(flow):
            arm = find(flow, "start_run_continues")["value"]["branches"][0]["modules"]
            arm[:] = [m for m in arm if m["id"] != self.REPORT]
        self.assertTrue(self.planted(skip, lambda f: stop_problems(f, self.REPORT), doc=stop_doc()))

    def test_plant_a_stop_before_start_run_that_does_not_end_the_run_is_caught_by_the_stop_rule(self):
        def goes_on(flow):
            transforms(find(flow, "window_stopped1"))["raise_when_failed"]["value"] = False
        self.assertTrue(self.planted(goes_on, lambda f: stop_problems(f, self.REPORT)))

    def test_plant_a_finish_run_with_no_stop_is_caught_by_the_finish_rule(self):
        def no_stop(flow):
            body = transforms(find(flow, "finish_run"))["body"]
            body["expr"] = body["expr"].replace(", stop: results.run_stop?.stop", "")
        self.assertTrue(self.planted(no_stop, finish_problems))

    def test_plant_a_print_that_differs_is_caught_by_the_print_rule(self):
        _, printed = printed_flow()
        changed = json.loads(printed)
        changed["summary"] = "another flow"
        self.assertTrue(print_problems(json.dumps(changed), self.FLOW))


if __name__ == "__main__":
    unittest.main()
