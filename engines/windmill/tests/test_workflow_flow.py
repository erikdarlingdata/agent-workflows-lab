"""Test of the Windmill flow that engines/windmill/workflow_flow.py builds from a workflow file (part 6a of #148).

    python engines/windmill/tests/test_workflow_flow.py

The built flow of workflows/morning-check.json is checked against the shapes of #148 section 4 and the rulings GW13 to GW16, one
rule each: a module for every id of the file, continue_on_error on every call, the path rule for every value, the loop that does not
stop at an item, the wait of the README, and a stop that reaches `report`. `push.py --workflow <file> --print` gives the same flow.
Each rule is a function that lists problems, and a named case plants one defect and fails when the rule does not list it. One smoke
case runs the built flow to its end here, in Node.js and the scripts, with a fake runner. Windmill is not started. Standard library
only, and the cases that run Node.js are skipped without node. One case of report_before_start also runs the same file through
engines/langgraph/interpreter.py, which needs LangGraph, and it is skipped without it.
"""

import copy
import io
import json
import os
import re
import tempfile
import shutil
import subprocess
import types
import unittest

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, decoded, expressions, inline_file, load, planted, sent, transforms

WINDMILL = ROOT / "engines" / "windmill"
BUILDER = load(WINDMILL / "workflow_flow.py", "workflow_flow")
PUSH = load(WINDMILL / "push.py", "push_for_workflow")
WORKFLOW_FILE = ROOT / "workflows" / "morning-check.json"
DOC = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
# GW37 (#148): the file that sets ledger.report_before_start true (#147 part 9b)
CHANGE_REVIEW = json.loads((ROOT / "workflows" / "change-review.json").read_text(encoding="utf-8"))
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


WAIT_CHECK_BODY = "({ authorization: null, body: results.answer?.body, requests: results.wait_for_approval?.requests })"
WAIT_END_INPUTS = {"answer_body": "results.answer?.body", "check_resume": "results.check_resume",
                   "requests": "results.wait_for_approval?.requests", "resume_url": "results.wait_for_approval?.resume_url"}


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
    # PR 279 review M1 and M2: two rules of the built flow. A wait that goes on after its
    # last try would not fail the run on a refused rebuild, and the loop must read the requests and the link of the wait, not
    # those of the first build: check_resume compares the `aud` of a token with the resume_url of the requests it is given.
    if wait.get("continue_on_error") is True:
        problems.append("wait_for_approval goes on after its last try (continue_on_error), and it must fail the run")
    check_body = BUILDER.unwrapped(transforms(mods["check_resume"]).get("body", {}).get("expr"))
    if check_body != WAIT_CHECK_BODY:
        problems.append(f"check_resume does not get the answer body and the requests of the wait: {str(check_body)[:80]!r}")
    end_in = {k: BUILDER.unwrapped(transforms(end).get(k, {}).get("expr")) for k in WAIT_END_INPUTS}
    problems += [f"wait_end {k} is {end_in[k]!r} and not {want!r}" for k, want in WAIT_END_INPUTS.items() if end_in[k] != want]
    return problems


def stop_problems(flow, report_first):
    """A stop after start_run must reach `report`: a list further up holds the first report module after the nest. A stop
    before start_run raises for a failure. GW37: the copy of `report` for a run that never started (report_before_start) holds
    the first report module as `<id>_at_<id of the stop>`, so a stop of that copy reaches it too."""
    problems = []

    def reports(mid):
        return mid == report_first or re.fullmatch(re.escape(report_first) + r"_at_[A-Za-z0-9_]+", mid) is not None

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
                    if not before_start and not raises and not any(any(reports(x["id"]) for x in lst) for lst, _ in here):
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


def continue_problems(flow):
    """Every branch on a continue reads the `continue` of the output of the step (`?.output?.continue`). The
    top-level `continue` of the runner's answer is false for a step that says error with continue true (#148, PR 207 B1)."""
    return [f"{m['id']}: the branch {b['expr']!r} does not read output?.continue"
            for m in walk(flow["value"]["modules"]) if m["value"]["type"] == "branchone"
            for b in m["value"]["branches"] if "continue" in b["expr"] and not b["expr"].endswith("?.output?.continue === true")]


CALL_FILES = ("runner_step.py", "lite_call.py")
# What the builder decides for a call by the step or the tool: the body, and the raise of a step with tries.
NOT_COMPARED = {"body", "arguments", "raise_when_unreachable", "max_body_bytes", "answer_only"}  # max_body_bytes: the size check of #212. answer_only: GW36, the parsed answer of a tool
# The settings of each call of a step or a tool, the values the built flow carries (#148 part 9 step 2b).
RUNNER_VARIABLES = {"runner_url": "$var:f/lab/step_runner_url", "runner_key": "$var:f/lab/step_runner_key"}
LITE_VARIABLES = {"lite_url": "$var:f/lab/lite_mcp_url", "lite_token": "$var:f/lab/lite_mcp_token"}
STEP_TIMEOUTS = {"morning-check-run-window": 60, "morning-check-run-ledger": 100, "morning-check-read-collection-log": 330,
                 "morning-check-lite-to-gate": 60, "collection-health-gate": 60, "morning-check-build-findings": 60,
                 "investigation-step": 420, "morning-check-check-input": 60, "number-check": 60, "morning-check-variants-input": 60,
                 "query-variants": 270, "query-variants-check": 60, "morning-check-build-approvals": 60,
                 "morning-check-finding-history": 60, "morning-check-write-report-with-ledger": 190, "approval-check-resume": 60,
                 "morning-check-approval-decide": 60, "fix-test": 375, "morning-check-write-report": 60}
LITE_TOOLS = ("list_servers", "get_collector_schedules", "get_blocked_process_reports", "get_deadlocks",
              "get_query_store_regressions", "get_server_config", "get_query_store_health")
IS_ERROR_FAILS = {"list_servers"}  # which also hides the token from its result, #696


def expected_settings(name):
    """The settings the call of this step or tool carries, or None for a name the table does not know."""
    if name in STEP_TIMEOUTS:
        return {"step": name, "timeout_seconds": STEP_TIMEOUTS[name], **RUNNER_VARIABLES}
    if name in LITE_TOOLS:
        return {"tool": name, "timeout_seconds": 60, **LITE_VARIABLES, **({"is_error_fails": True} if name in IS_ERROR_FAILS else {})}
    return None


def call_name(m):
    t = transforms(m)
    return t["tool"]["value"] if script_of(m) == "lite_call.py" else t["step"]["value"]


def settings_of(m):
    return {k: t["value"] for k, t in transforms(m).items() if t["type"] == "static" and k not in NOT_COMPARED}


def setting_problems(flow):
    """Each call of a step or a tool carries the settings the table above gives it (is_error_fails of List servers, which also hides
    the token from its result, #696)."""
    problems = []
    for m in walk(flow["value"]["modules"]):
        if script_of(m) in CALL_FILES and expected_settings(call_name(m)) not in (None, settings_of(m)):
            problems.append(f"{m['id']}: the settings {settings_of(m)} are not those of a call of {call_name(m)}")
    return problems


def whole_body_problems(flow, doc):
    """A step whose whole body is a path through a step that goes on has `?? {}` after the path (GW20)."""
    go_on = {e["id"] for e in doc_entries(doc) if "step" in e and e.get("on_false") == "go_on"}
    problems = []
    for e in doc_entries(doc):
        if "step" in e and isinstance(e.get("in"), str) and e["in"].split(".")[0] in go_on:
            m = next(x for x in walk(flow["value"]["modules"]) if x["id"] in (e["id"], e["id"] + "_call") and x["value"]["type"] == "rawscript")
            if not BUILDER.unwrapped(transforms(m)["body"]["expr"]).endswith(" ?? {}"):
                problems.append(f"{e['id']}: the body reads a step that goes on and does not end in `?? {{}}`")
    return problems


RETRY_SPACING = 2  # seconds, the spacing of the built flow's retries


def spacing_problems(flow):
    """A retry waits RETRY_SPACING seconds (GW9: 2 seconds)."""
    return [f"{m['id']}: a retry {m['retry']['constant']['seconds']} seconds apart, not {RETRY_SPACING}"
            for m in walk(flow["value"]["modules"]) if "retry" in m and m["retry"]["constant"]["seconds"] != RETRY_SPACING]


# The clock of the module that gives a step its $now, which it takes once per run of the step (GW7).
CLOCK = "new Date().toISOString().replace(/\\.\\d+Z$/, 'Z')"


def now_problems(flow, doc):
    """Each $now of the file is read from the clock module of its own step (`<id>_now`, in the form of CLOCK), in the step and in the
    wait that builds the step's input again, and never from the clock of the run (run_at)."""
    problems = []
    everything = list(walk(flow["value"]["modules"]))
    for e in doc_entries(doc):
        if "step" not in e or not isinstance(e.get("in"), dict):
            continue
        for key, spec in e["in"].items():
            if spec != "$now":
                continue
            clock = next((x for x in everything if x["id"] == e["id"] + "_now"), None)
            if clock is None or CLOCK not in transforms(clock)["value"]["expr"]:
                problems.append(f"{e['id']}: no clock module of its own in the form of CLOCK")
            read = re.compile(rf"\b{key}: results\.(?:[A-Za-z0-9_]+\?\.)*{e['id']}_now\?\.now\b")
            bodies = [transforms(x)["body"]["expr"] for x in everything if x["id"] in (e["id"], e["id"] + "_call")
                      and x["value"]["type"] == "rawscript"]
            if doc.get("approval", {}).get("after") == e["id"]:
                bodies.append(transforms(next(x for x in everything if x["id"] == "wait_for_approval"))["rebuild"]["expr"])
            problems += [f"{e['id']}: {key} is not read from {e['id']}_now" for body in bodies if not read.search(body)]
    return problems


def ledger_stop_problems(flow):
    """A ledger that did not start or finish the run fails the job (rule 6): both stop records raise."""
    return [f"{mid}: a stop record that does not raise for a failed stop" for mid in ("start_run_stopped", "finish_run_stopped")
            if transforms(find(flow, mid))["raise_when_failed"]["value"] is not True]


def identity_problems(flow):
    """The window gets the execution id of the run, which run_window.py checks (GW3: 1 to 40 letters and digits), and the engine."""
    body = transforms(find(flow, "window"))["body"]["expr"]
    return [f"window: {want} is not in the body" for want in ("execution_id: results.engine_run?.execution_id", 'engine: "windmill"')
            if want not in body]


def all_problems(flow, doc, report_first):
    return (module_problems(flow, doc) + call_problems(flow, doc) + transform_problems(flow) + loop_problems(flow)
            + wait_problems(flow) + stop_problems(flow, report_first) + finish_problems(flow) + continue_problems(flow)
            + setting_problems(flow) + whole_body_problems(flow, doc) + spacing_problems(flow) + now_problems(flow, doc)
            + ledger_stop_problems(flow) + identity_problems(flow))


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
        self.answers, self.calls, self.waits = answers, [], []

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
        seen = decoded(m, given)
        if file == "set_fields.py":
            return seen["value"]
        if file == "engine_run.py":
            return {"execution_id": "abc", "resume_url": "wm/resume", "run_key": "windmill:abc", "run_at": "2026-12-05T06:00:00Z"}
        if file == "runner_step.py":
            self.calls.append((given["step"], seen["body"]))
            answer = self.answers.get(given["step"], {"status": "ok", "continue": True, "output": {"continue": True}})
            return answer(seen["body"]) if callable(answer) else answer
        if file == "lite_call.py":
            return {"content": [{"text": {}}]}
        if file == "wait_step.py":
            self.waits.append(seen)
            return {"requests": [{"request": {"request_id": "r1"}}], "resume_url": "wm/resume/1", "wait_until": "2999-01-01T00:00:00Z"}
        if file == "stop_run.py":
            raise Stopped(seen["message"])
        return load(FLOW_DIR / file, file[:-3]).main(**given)


def ok(**output):
    return {"status": "ok", "continue": True, "output": {"continue": True, **output}}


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


# Part 8b of #148: the small file of the effect, on_false end and start_run's decision cases (not workflows/oncall.json)
EFFECT_FILE = WINDMILL / "tests" / "effect_flow.json"
LEDGER = "morning-check-run-ledger"


def effect_doc():
    return json.loads(EFFECT_FILE.read_text(encoding="utf-8"))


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
        window = walk.calls[0][1]
        self.assertEqual((window["execution_id"], window["engine"]), ("abc", "windmill"))
        ledger = [b for s, b in walk.calls if s == "run-ledger"]
        self.assertEqual([b["call"] for b in ledger], ["start_run", "finish_run"])
        self.assertEqual(ledger[0]["run_key"], "k")
        self.assertIsNone(ledger[1]["stop"])
        self.assertEqual(ledger[1]["report"]["status"], "ok")
        self.assertLess(steps.index("morning-check-write-report-with-ledger"), len(steps) - steps[::-1].index("run-ledger") - 1)
        self.assertEqual(steps[-2:], ["fix-test", "morning-check-write-report"])
        fixes = walk.calls[-1][1]
        self.assertEqual((fixes["mode"], fixes["resume_url"]), ("fixes", "wm/resume/1"))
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

    def test_a_step_that_says_error_with_continue_true_goes_on_to_the_investigations_and_the_approval_wait(self):
        # build_findings with one failed read and a finding: the runner's own `continue` is false, the step's output says true.
        built = {"morning-check-build-findings": {"status": "error", "continue": False,
                                                   "output": {"continue": True, "findings": [{"id": "f1", "investigate": {}}]}}}
        walk = self.run_flow(BUILDER.build(DOC), built)
        steps = [s for s, _ in walk.calls]
        self.assertIn("investigation-step", steps)
        self.assertIn("morning-check-build-approvals", steps)
        self.assertEqual(len(walk.waits), 1)
        self.assertEqual(steps[-2:], ["fix-test", "morning-check-write-report"])
        # and a step whose output says false stops the list however the runner's top-level answer reads
        refused = {"morning-check-build-findings": {"status": "ok", "continue": True, "output": {"continue": False, "findings": []}}}
        steps = [s for s, _ in self.run_flow(BUILDER.build(DOC), refused).calls]
        self.assertNotIn("investigation-step", steps)

    def test_the_gate_gets_an_empty_body_after_a_to_gate_stop(self):
        gone = {"morning-check-lite-to-gate": {"status": "error", "continue": False}}
        walk = self.run_flow(BUILDER.build(DOC), gone)
        self.assertEqual([b for s, b in walk.calls if s == "collection-health-gate"], [{}])

    def test_the_wait_builds_the_input_again_with_a_clock_that_it_can_read_through_the_nest_of_a_stop(self):
        # The walk here keeps every result in one table, so it reads a hidden id too: the path itself is what is checked. A module
        # in a branch arm is readable outside only through the export of that arm (M2 of PR 207).
        walk = self.run_flow(BUILDER.build(stop_doc()), {})
        self.assertRegex(walk.waits[0]["rebuild"]["now"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        rebuild = transforms(find(BUILDER.build(stop_doc()), "wait_for_approval"))["rebuild"]["expr"]
        self.assertIn("now: results.listed_continues?.approvals_now?.now", rebuild)
        self.assertIn("now: results.approvals_now?.now", transforms(find(BUILDER.build(DOC), "wait_for_approval"))["rebuild"]["expr"])

    def ledger_bodies(self, flow, answers):
        return [b for s, b in self.run_flow(flow, answers).calls if s == "run-ledger"]

    def test_start_run_sends_scheduled_for_and_started_by_from_the_paths_of_the_file_and_null_for_a_key_it_leaves_out(self):
        # GW21 (#222): each key is a path read like run_key, so the two values here differ from each other and from the run key.
        window = ok(window_end="2026-12-05T06:00:00Z", window_hours=24, expected_collectors=["c1"], ledger_run_key="k", run_key="k",
                    rerun=None, scheduled_for="2026-12-05T05:30:00Z", started_by="schedule")
        answers = {"morning-check-run-window": window}
        body = self.ledger_bodies(BUILDER.build(DOC), answers)[0]
        self.assertEqual((body["run_key"], body["scheduled_for"], body["started_by"]), ("k", "2026-12-05T05:30:00Z", "schedule"))
        gone = copy.deepcopy(DOC)
        del gone["ledger"]["scheduled_for"]
        body = self.ledger_bodies(BUILDER.build(gone), answers)[0]
        self.assertEqual((body["scheduled_for"], body["started_by"]), (None, "schedule"))
        gone = copy.deepcopy(DOC)
        del gone["ledger"]["started_by"]
        body = self.ledger_bodies(BUILDER.build(gone), answers)[0]
        self.assertEqual((body["scheduled_for"], body["started_by"]), ("2026-12-05T05:30:00Z", None))
        # a path may also be a $ value of the run, as run_key may
        own = copy.deepcopy(DOC)
        own["ledger"]["started_by"] = "$run.trigger"
        self.assertEqual(self.ledger_bodies(BUILDER.build(own), answers)[0]["started_by"], "manual")
        # the finish call carries neither
        self.assertNotIn("scheduled_for", self.ledger_bodies(BUILDER.build(DOC), answers)[1])

    def test_finish_run_sends_the_whole_answer_of_the_report_step_the_file_names_and_no_report_for_a_file_that_names_none(self):
        # GW22a (#222): the step named by ledger.report, not the last entry of report.
        written = ok(findings_complete=True, md_path="r.md")
        history = {"status": "ok", "continue": True, "output": {"continue": True, "history": "h"}}
        answers = {"morning-check-write-report-with-ledger": written, "morning-check-finding-history": history}
        self.assertEqual(self.ledger_bodies(BUILDER.build(DOC), answers)[1]["report"], written)
        named = copy.deepcopy(DOC)
        named["ledger"]["report"] = "history"
        self.assertEqual(self.ledger_bodies(BUILDER.build(named), answers)[1]["report"], history)
        none = copy.deepcopy(DOC)
        del none["ledger"]["report"]
        # GW25 (#227) refuses a morning-check file with no ledger.report, so the copy takes a name outside REPORT_WORKFLOWS
        none["workflow"] = "change-review"
        self.assertIsNone(self.ledger_bodies(BUILDER.build(none), answers)[1]["report"])

    def test_a_clean_stop_in_parts_followed_by_a_failed_report_write_gives_finish_run_the_failed_write(self):
        # GW23 (#222): after a clean stop in parts, report still runs, and the failed write is the night's stop.
        doc = stop_doc()
        flow = BUILDER.build(doc)
        clean = {"morning-check-list-servers": {"status": "empty", "continue": False, "output": {"outcome": "no_servers"}}}
        failed = {"morning-check-write-report-with-ledger": {"status": "error", "continue": False}}
        walk = Smoke(self.node, dict(ANSWERS, **clean, **failed))
        with self.assertRaisesRegex(Stopped, "write stopped the run with status error"):
            walk.modules(flow["value"]["modules"], {}, {})
        self.assertEqual(walk.calls[-1][1]["stop"], {"step": "write", "status": "error", "outcome": None})
        # the first failure stays when a later stop fails too, and the first clean stop stays when a later stop is clean
        both = {"morning-check-list-servers": {"status": "error", "continue": False}, **failed}
        walk = Smoke(self.node, dict(ANSWERS, **both))
        with self.assertRaisesRegex(Stopped, "listed stopped the run with status error"):
            walk.modules(flow["value"]["modules"], {}, {})
        self.assertEqual(walk.calls[-1][1]["stop"]["step"], "listed")
        later = {"morning-check-write-report-with-ledger": {"status": "empty", "continue": False, "output": {"outcome": "none"}}}
        walk = Smoke(self.node, dict(ANSWERS, **clean, **later))
        walk.modules(flow["value"]["modules"], {}, {})
        self.assertEqual(walk.calls[-1][1]["stop"], {"step": "listed", "status": "empty", "outcome": "no_servers"})

    def test_a_clean_stop_of_the_write_ends_the_run_with_no_approval_wait_and_no_fix_test_call(self):
        # LangGraph and n8n end the run at any stop, so Windmill asks no one to approve fixes after one: a write that answers ok with
        # continue false (the night's files are already on disk) is a clean stop, and the run is not failed by it either.
        flow = BUILDER.build(DOC)
        stopped = {"morning-check-write-report-with-ledger": {"status": "ok", "continue": False, "output": {"continue": False}}}
        walk = self.run_flow(flow, stopped)
        steps = [s for s, _ in walk.calls]
        self.assertEqual(walk.waits, [])
        self.assertNotIn("fix-test", steps)
        finish = [b for s, b in walk.calls if s == "run-ledger"][-1]
        self.assertEqual((finish["call"], finish["stop"]["step"], finish["stop"]["status"]), ("finish_run", "write", "ok"))
        # the same file with no stop asks once and runs the fixes, so the case above is the stop's doing
        walk = self.run_flow(flow, {})
        self.assertEqual(len(walk.waits), 1)
        self.assertIn("fix-test", [s for s, _ in walk.calls])

    def test_a_step_level_when_runs_the_step_when_the_output_of_the_named_step_continues_and_skips_it_otherwise(self):
        # N1 of PR 207: the file of the morning check has no step-level when, so no case built one.
        doc = copy.deepcopy(DOC)
        next(e for e in doc["parts"] if e["id"] == "variants_input")["when"] = "build"
        flow = BUILDER.build(doc)
        # the runner's own continue is false and the output's is true: the step runs
        failed_read = {"morning-check-build-findings": {"status": "error", "continue": False,
                                                         "output": {"continue": True, "findings": [{"id": "f1", "investigate": {}}]}}}
        self.assertIn("morning-check-variants-input", [s for s, _ in self.run_flow(flow, failed_read).calls])
        # the runner's continue is true and the output's is false: the step is skipped, and nothing calls it
        refused = {"morning-check-build-findings": {"status": "ok", "continue": True, "output": {"continue": False, "findings": []}}}
        self.assertNotIn("morning-check-variants-input", [s for s, _ in self.run_flow(flow, refused).calls])

    def test_two_stops_in_one_list_give_finish_run_the_stop_of_the_inner_one(self):
        # N1 of PR 207: the export of the arm of the first stop carries the stop of the nest inside it.
        doc = stop_doc()
        next(e for e in doc["parts"] if e["id"] == "build").pop("on_false")
        flow = BUILDER.build(doc)
        self.assertEqual(all_problems(flow, doc, DOC["report"][0]["id"]), [])
        walk = Smoke(self.node, dict(ANSWERS, **{"morning-check-build-findings": {"status": "error", "continue": False}}))
        with self.assertRaisesRegex(Stopped, "build stopped the run with status error"):
            walk.modules(flow["value"]["modules"], {}, {})
        steps = [s for s, _ in walk.calls]
        self.assertIn("morning-check-write-report-with-ledger", steps)
        self.assertNotIn("investigation-step", steps)
        self.assertEqual(walk.calls[-1][1]["stop"], {"step": "build", "status": "error", "outcome": None})

    def test_the_rebuild_of_the_wait_holds_the_clock_of_the_first_build_and_no_resume_url(self):
        # N1 of PR 207: wait_step.py refuses a rebuild with a resume_url and adds the link of its own job, and the walk stubs it.
        rebuild = self.run_flow(BUILDER.build(DOC), {}).waits[0]["rebuild"]
        self.assertRegex(rebuild["now"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertNotIn("resume_url", rebuild)
        self.assertEqual(set(rebuild), set(next(e for e in DOC["parts"] if e["id"] == "approvals")["in"]) - {"resume_url"})

    # ---- part 8b of #148: the effect (GW31), on_false end (GW34) and start_run's decision (GW35), on a small file of the test's own
    def effect_run(self, doc, ledger=None, **answers):
        """The built flow of `doc` run with a fake runner. A runner call that has no answer here is answered ok. The ledger
        answers every call from `ledger` (a dict of call name to answer) and else with ok: decision started, go, finished."""
        said = {"start_run": ok(decision="started"), "begin_step": ok(decision="go", attempts=2), "finish_step": ok(),
                "finish_run": ok(), **(ledger or {})}
        base = {"morning-check-run-window": ok(key="k1"), LEDGER: lambda body: said[body["call"]]}
        walk = Smoke(self.node, {**base, **answers})
        try:
            result = walk.modules(BUILDER.build(doc)["value"]["modules"], {}, {})
            return walk, result, None
        except Stopped as problem:
            return walk, None, str(problem)

    @staticmethod
    def ledger_calls(walk):
        return [b for s, b in walk.calls if s == LEDGER]

    @staticmethod
    def steps(walk):
        return [s for s, _ in walk.calls if s != LEDGER]

    def test_an_effect_sends_begin_step_before_its_entries_and_finish_step_finished_after_them_with_the_bodies_of_langgraph(self):
        walk, _, failure = self.effect_run(effect_doc())
        self.assertIsNone(failure)
        calls = self.ledger_calls(walk)
        self.assertEqual([c["call"] for c in calls], ["start_run", "begin_step", "finish_step", "finish_run"])
        self.assertEqual(calls[1], {"call": "begin_step", "step_name": "oncall-submit", "effect_key": "submit:k1",
                                    "stale_after_seconds": 900, "take_over_stale": 1, "run_key": "windmill:abc"})
        self.assertEqual(calls[2], {"call": "finish_step", "effect_key": "submit:k1", "attempt": 2, "step_status": "finished",
                                    "run_key": "windmill:abc"})
        # begin_step comes before the entry and finish_step after it, and the entries after the effect run
        order = [s if s != LEDGER else b["call"] for s, b in walk.calls]
        self.assertEqual(order[order.index("begin_step"):order.index("finish_step") + 1], ["begin_step", "oncall-submit", "finish_step"])
        self.assertEqual(self.steps(walk).count("number-check"), 2)
        self.assertIsNone(calls[3]["stop"])
        self.assertEqual(calls[3]["report"]["status"], "ok")
        # take_over_stale and step_name come from the file when it sets them
        doc = effect_doc()
        doc["report"][1]["effect"].update(take_over_stale=0, step_name="lab-submit")
        body = self.ledger_calls(self.effect_run(doc)[0])[1]
        self.assertEqual((body["take_over_stale"], body["step_name"]), (0, "lab-submit"))

    def test_a_begin_step_that_does_not_say_go_stops_the_run_and_the_entries_of_the_effect_do_not_run(self):
        stopped = {"step": "submit_effect", "status": "ok"}
        for decision, outcome in (("already_done", "already_submitted"), ("in_progress", "submit_in_progress"),
                                  ("stale", "submit_in_progress")):
            with self.subTest(decision=decision):
                begin = {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "decision": decision}}
                walk, _, failure = self.effect_run(effect_doc(), {"begin_step": begin})
                self.assertIsNone(failure)
                self.assertEqual([c["call"] for c in self.ledger_calls(walk)], ["start_run", "begin_step", "finish_run"])
                self.assertNotIn("oncall-submit", self.steps(walk))
                finish = self.ledger_calls(walk)[-1]
                self.assertEqual(finish["stop"], {**stopped, "outcome": outcome})
                self.assertIsNone(finish["report"])  # the stop ends the report list, so `after` did not run
                self.assertEqual(self.steps(walk).count("number-check"), 1)
        # a refused begin_step, no answer, and a decision that is not known stop with ledger_failed, which fails the run
        unknown = {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "decision": "later"}}
        refused = {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": "unavailable"}}
        for name, begin in (("unknown", unknown), ("refused", refused), ("no answer", {"error": {"message": "x"}})):
            with self.subTest(begin=name):
                walk, _, failure = self.effect_run(effect_doc(), {"begin_step": begin})
                self.assertEqual(self.ledger_calls(walk)[-1]["stop"], {"step": "submit_effect", "status": "error", "outcome": "ledger_failed"})
                self.assertRegex(failure, "submit_effect stopped the run with status error")
                self.assertNotIn("oncall-submit", self.steps(walk))

    def test_a_stop_in_release_on_sends_finish_step_failed_and_any_other_stop_sends_none(self):
        def submit(outcome):
            return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": outcome}}
        for outcome in ("submit_refused", "bad_input"):
            with self.subTest(outcome=outcome):
                walk, _, failure = self.effect_run(effect_doc(), **{"oncall-submit": submit(outcome)})
                calls = self.ledger_calls(walk)
                self.assertEqual([c["call"] for c in calls], ["start_run", "begin_step", "finish_step", "finish_run"])
                self.assertEqual(calls[2], {"call": "finish_step", "effect_key": "submit:k1", "attempt": 2, "step_status": "failed",
                                            "run_key": "windmill:abc"})
                self.assertEqual(calls[3]["stop"], {"step": "submit", "status": "error", "outcome": outcome})
                self.assertRegex(failure, "submit stopped the run with status error")
        # the effect may have happened: the key stays begun, whatever the stop is
        for name, answer in (("another outcome", submit("submit_unknown")), ("no outcome", submit(None)),
                             ("no output", {"status": "error", "continue": False}), ("no answer", {"error": {"message": "x"}})):
            with self.subTest(stop=name):
                walk, _, _ = self.effect_run(effect_doc(), **{"oncall-submit": answer})
                self.assertEqual([c["call"] for c in self.ledger_calls(walk)], ["start_run", "begin_step", "finish_run"])
                self.assertEqual(self.ledger_calls(walk)[-1]["stop"]["step"], "submit")

    def test_a_finish_step_the_ledger_refuses_ends_the_run_with_ledger_failed_after_a_finish_and_after_a_release(self):
        refused = {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": "unavailable"}}
        ledger_failed = {"step": "submit_effect", "status": "error", "outcome": "ledger_failed"}
        walk, _, failure = self.effect_run(effect_doc(), {"finish_step": refused})
        self.assertEqual(self.ledger_calls(walk)[-1]["stop"], ledger_failed)
        self.assertRegex(failure, "submit_effect stopped the run with status error")
        self.assertEqual(self.steps(walk).count("number-check"), 1)  # `after` did not run
        released = {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": "submit_refused"}}
        walk, _, failure = self.effect_run(effect_doc(), {"finish_step": refused}, **{"oncall-submit": released})
        self.assertEqual(self.ledger_calls(walk)[-1]["stop"], ledger_failed)
        self.assertIsNotNone(failure)

    def test_a_when_on_an_effect_skips_the_whole_effect_and_the_entries_after_it_still_run(self):
        doc = effect_doc()
        doc["report"][1]["when"] = "prepare"
        for goes_on, calls in ((False, ["start_run", "finish_run"]), (True, ["start_run", "begin_step", "finish_step", "finish_run"])):
            with self.subTest(prepare_goes_on=goes_on):
                prepare = ok() if goes_on else {"status": "empty", "continue": False, "output": {"continue": False, "outcome": "no_request"}}
                walk, _, failure = self.effect_run(doc, **{"number-check": prepare})
                self.assertIsNone(failure)
                self.assertEqual([c["call"] for c in self.ledger_calls(walk)], calls)
                self.assertEqual("oncall-submit" in self.steps(walk), goes_on)
                self.assertEqual(self.steps(walk).count("number-check"), 2)  # `after` runs either way
        # the stop of `prepare` is a stop of parts, and report runs: `after` ran after the skipped effect
        walk, _, _ = self.effect_run(doc, **{"number-check": {"status": "empty", "continue": False, "output": {"continue": False}}})
        self.assertEqual(self.ledger_calls(walk)[-1]["stop"]["step"], "prepare")
        self.assertIn("number-check", self.steps(walk)[self.steps(walk).index("number-check") + 1:])

    def test_a_stop_of_an_entry_with_on_false_end_goes_to_finish_run_with_no_report_and_runs_no_entry_of_report(self):
        clean = {"status": "empty", "continue": False, "output": {"continue": False, "outcome": "no_gate"}}
        walk, _, failure = self.effect_run(effect_doc(), **{"collection-health-gate": clean})
        self.assertIsNone(failure)
        self.assertEqual(self.steps(walk), ["morning-check-run-window", "collection-health-gate"])
        calls = self.ledger_calls(walk)
        self.assertEqual([c["call"] for c in calls], ["start_run", "finish_run"])
        self.assertEqual(calls[1]["stop"], {"step": "gate", "status": "empty", "outcome": "no_gate"})
        self.assertIsNone(calls[1]["report"])
        # an end stop that is a failure still ends the run failed, after finish_run
        failed = {"status": "error", "continue": False}
        walk, _, failure = self.effect_run(effect_doc(), **{"collection-health-gate": failed})
        self.assertRegex(failure, "gate stopped the run with status error")
        self.assertEqual(self.steps(walk), ["morning-check-run-window", "collection-health-gate"])
        # the same stop with the default on_false goes on to report, as before
        doc = effect_doc()
        del doc["parts"][1]["on_false"]
        walk, _, _ = self.effect_run(doc, **{"collection-health-gate": clean})
        self.assertIn("oncall-submit", self.steps(walk))
        self.assertIsNotNone(self.ledger_calls(walk)[-1]["report"])
        # a stop of another entry (`prepare`, no end) goes on to report in the file that has an end entry
        walk, _, _ = self.effect_run(effect_doc(), **{"number-check": {"status": "empty", "continue": False, "output": {"continue": False}}})
        self.assertIn("oncall-submit", self.steps(walk))
        self.assertEqual(self.ledger_calls(walk)[-1]["stop"]["step"], "prepare")

    def test_an_end_stop_at_an_around_entry_keeps_the_finish_step_rule_of_the_effect_and_then_ends_the_run(self):
        def claim(outcome):
            return {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "outcome": outcome}}
        doc = effect_doc()
        doc["parts"] = [doc["parts"][0], {"id": "claim", "step": "oncall-claim", "in": "window.output", "on_false": "end"},
                        {"id": "claim_effect", "effect": {"key": "window.output.key", "around": ["claim"], "stale_after_seconds": 900,
                                                          "stops": {"already_done": "done", "in_progress": "busy"},
                                                          "release_on": ["claim_refused"]}}]
        doc["report"] = [{"id": "after", "step": "number-check"}]
        walk, _, failure = self.effect_run(doc, **{"oncall-claim": claim("claim_refused")})
        self.assertIsNone(failure)
        calls = self.ledger_calls(walk)
        self.assertEqual([c["call"] for c in calls], ["start_run", "begin_step", "finish_step", "finish_run"])
        self.assertEqual(calls[1]["effect_key"], "k1")
        self.assertEqual((calls[2]["step_status"], calls[2]["attempt"]), ("failed", 2))
        self.assertEqual(calls[3]["stop"], {"step": "claim", "status": "ok", "outcome": "claim_refused"})
        self.assertIsNone(calls[3]["report"])
        self.assertNotIn("number-check", self.steps(walk))
        walk, _, _ = self.effect_run(doc, **{"oncall-claim": claim("something_else")})
        self.assertEqual([c["call"] for c in self.ledger_calls(walk)], ["start_run", "begin_step", "finish_run"])
        self.assertNotIn("number-check", self.steps(walk))

    # ---- M1 of PR 252: an around entry is readable after its effect, as the LangGraph interpreter reads it (its state holds the answer
    # of an entry that ran, and nothing for one that did not: a read gives null, and a whole body read gives {}). The bodies below are
    # what the interpreter gives (engines/langgraph/interpreter.py: finish_run's `report` is s.get(<ledger.report>) when it is an
    # object, else null; body_of reads a whole path as the value, or {} when it is missing), written here because the Windmill CI
    # shards do not install LangGraph.
    SUBMITTED = {"status": "ok", "continue": True, "output": {"continue": True, "outcome": "submitted", "marker": "s1"}}
    REFUSED = {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": "submit_refused"}}
    AFTER = {"id": "after", "step": "morning-check-build-findings", "in": "submit.output"}

    def oncall_run(self, doc, ledger=None, **answers):
        """workflows/oncall.json (or a copy) run with the fake runner: every step answers ok, and the ledger as in effect_run."""
        said = {"start_run": ok(decision="started"), "begin_step": ok(decision="go", attempts=2), "finish_step": ok(),
                "finish_run": ok(), **(ledger or {})}
        base = {"investigation-request-pick": ok(request={"request_id": "r1"}), "oncall-window": ok(log_reads=[]),
                "run-ledger": lambda body: said[body["call"]]}
        walk = Smoke(self.node, {**base, **answers})
        try:
            walk.modules(BUILDER.build(doc)["value"]["modules"], {}, {"families": ["f1"], "max_brief_bytes": 1000})
            return walk, None
        except Stopped as problem:
            return walk, str(problem)

    @staticmethod
    def oncall_ledger(walk):
        return [b for s, b in walk.calls if s == "run-ledger"]

    @staticmethod
    def oncall_doc(**ledger):
        doc = json.loads((ROOT / "workflows" / "oncall.json").read_text(encoding="utf-8"))
        doc["ledger"].update(ledger)
        return doc

    def test_ledger_report_names_an_around_entry_and_finish_run_gets_its_answer_when_it_ran_and_null_when_it_did_not(self):
        doc = self.oncall_doc(report="submit")
        for name, ledger, answers, report, failure in (
                ("submitted", {}, {"oncall-submit": self.SUBMITTED}, self.SUBMITTED, None),
                # the submit stopped at an outcome that frees the key: the run ends failed after finish_run, which has the answer
                ("refused", {}, {"oncall-submit": self.REFUSED}, self.REFUSED, "submit stopped the run with status error"),
                # begin_step stopped the effect: the submit did not run
                ("already_done", {"begin_step": {"status": "ok", "continue": False,
                                                 "output": {"status": "ok", "continue": False, "decision": "already_done"}}},
                 {"oncall-submit": self.SUBMITTED}, None, None)):
            with self.subTest(name):
                walk, problem = self.oncall_run(doc, ledger, **answers)
                if failure is None:
                    self.assertIsNone(problem)
                else:
                    self.assertRegex(problem, failure)
                self.assertEqual(self.oncall_ledger(walk)[-1]["call"], "finish_run")
                self.assertEqual(self.oncall_ledger(walk)[-1]["report"], report)
                self.assertEqual("oncall-submit" in self.steps(walk), name != "already_done")
        # a `when` that skips the effect leaves the submit unrun too
        skipped = self.oncall_doc(report="submit")
        skipped["report"][-1]["when"] = "number_check"
        walk, problem = self.oncall_run(skipped, **{"number-check": {"status": "empty", "continue": False, "output": {"continue": False}},
                                                     "oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        self.assertNotIn("oncall-submit", self.steps(walk))
        self.assertIsNone(self.oncall_ledger(walk)[-1]["report"])

    # ---- #255: an around entry named like a key of the effect's answer (stopped, go_on) is read from the around answers, not shadowed.
    # The interpreter (engines/langgraph/interpreter.py) gives finish_run `report` = the answer of the entry ledger.report names
    # (s.get(report_step)), stop null, and the run succeeds; for `go_on` that is what it does today. An id `stopped` is an engine
    # node of the interpreter, which GW38 makes the checker refuse, so the builder refuses that file (the case below).
    def renamed_submit(self, name):
        doc = self.oncall_doc(report=name)
        entry = next(e for e in doc["report"] if e["id"] == "submit")
        entry["id"] = name
        effect = next(e for e in doc["report"] if "effect" in e)
        effect["effect"]["around"] = [name]
        doc["report"].append({**self.AFTER, "in": f"{name}.output"})
        return doc

    def check_renamed_submit(self, name):
        doc = self.renamed_submit(name)
        walk, problem = self.oncall_run(doc, **{"oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        finish = self.oncall_ledger(walk)[-1]
        self.assertEqual(finish["call"], "finish_run")
        self.assertEqual(finish["report"], self.SUBMITTED)
        self.assertIsNone(finish["stop"])
        self.assertEqual([b for s, b in walk.calls if s == "morning-check-build-findings"][-1], self.SUBMITTED["output"])
        # begin_step stopped the effect: the entry did not run, and finish_run gets no report
        done = {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "decision": "already_done"}}
        walk, problem = self.oncall_run(doc, {"begin_step": done}, **{"oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        self.assertNotIn("oncall-submit", self.steps(walk))
        self.assertIsNone(self.oncall_ledger(walk)[-1]["report"])

    def test_an_around_entry_named_stopped_is_refused_by_the_builder_because_the_checker_refuses_the_id(self):
        doc = self.renamed_submit("stopped")
        with self.assertRaisesRegex(ValueError, r"the workflow file is refused: .*id stopped: the langgraph engine keeps"):
            BUILDER.build(doc)

    def test_an_around_entry_named_go_on_gives_finish_run_its_answer_and_the_run_succeeds(self):
        self.check_renamed_submit("go_on")

    def test_a_step_after_the_effect_reads_the_output_of_an_around_entry_and_gets_an_empty_body_when_the_effect_did_not_run(self):
        doc = self.oncall_doc()
        doc["report"].append(self.AFTER)
        walk, problem = self.oncall_run(doc, **{"oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        self.assertEqual([b for s, b in walk.calls if s == "morning-check-build-findings"][-1], self.SUBMITTED["output"])
        # the effect's `when` skipped it: the submit did not run, and the step after it runs and gets {}, as the interpreter gives
        doc["report"][-2]["when"] = "number_check"
        walk, problem = self.oncall_run(doc, **{"number-check": {"status": "empty", "continue": False, "output": {"continue": False}},
                                                 "oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        self.assertNotIn("oncall-submit", self.steps(walk))
        self.assertEqual([b for s, b in walk.calls if s == "morning-check-build-findings"][-1], {})
        # begin_step stopped the effect (already_done): the stop ends the report list, so the step that reads the submit does not run
        done = {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "decision": "already_done"}}
        doc["report"][-2].pop("when")
        walk, problem = self.oncall_run(doc, {"begin_step": done}, **{"oncall-submit": self.SUBMITTED})
        self.assertIsNone(problem)
        self.assertNotIn("morning-check-build-findings", self.steps(walk))
        self.assertEqual([b["call"] for b in self.oncall_ledger(walk)], ["start_run", "begin_step", "finish_run"])

    def test_start_run_that_answers_already_succeeded_ends_the_run_there_with_that_outcome_and_the_other_decisions_go_on(self):
        succeeded = {"status": "ok", "continue": False, "output": {"status": "ok", "continue": False, "decision": "already_succeeded"}}
        walk, result, failure = self.effect_run(effect_doc(), {"start_run": succeeded})
        self.assertIsNone(failure)
        self.assertEqual(self.steps(walk), ["morning-check-run-window"])
        self.assertEqual([c["call"] for c in self.ledger_calls(walk)], ["start_run"])
        self.assertEqual(result["stopped"], "already_succeeded")
        self.assertEqual(result["stop"], {"step": "start_run", "status": "ok", "outcome": "already_succeeded"})
        for decision in ("started", "restarted", "resumed"):
            with self.subTest(decision=decision):
                walk, result, failure = self.effect_run(effect_doc(), {"start_run": ok(decision=decision)})
                self.assertIsNone(failure)
                self.assertEqual([c["call"] for c in self.ledger_calls(walk)][-1], "finish_run")
        # the morning check ends the same way
        said = {"start_run": succeeded}
        walk = self.run_flow(BUILDER.build(DOC), {"run-ledger": lambda body: said.get(body["call"], ok())})
        self.assertEqual([s for s, _ in walk.calls], ["morning-check-run-window", "run-ledger"])


# ---- GW37 (#148): ledger.report_before_start, built for workflows/change-review.json (#147 part 9b). The rule is the one of
# engines/langgraph/interpreter.py: a clean stop (ok or empty, GW37b) with the default on_false at or before start_after runs the
# report with no start_run and no finish_run; a stop with any other status runs no report and fails the run (GW37a); an `end` stop
# there ends the run with no report (GW34); a failure of the report fails the run. The key false or left out builds today's flow.
REPORT_STEP = "change-review-write-run-report"


def clean_stop(status, outcome="no_change"):
    return {"status": status, "continue": False, "output": {"status": status, "continue": False, "outcome": outcome}}


def planted_builder(old, new):
    """A copy of workflow_flow.py with the text `old` made `new`, which must occur once. The copy keeps the real path, from which
    the builder finds the checker."""
    path = WINDMILL / "workflow_flow.py"
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise AssertionError(f"the planted text occurs {text.count(old)} times in workflow_flow.py: {old[:80]!r}")
    module = types.ModuleType("workflow_flow_planted")
    module.__file__ = str(path)
    exec(compile(text.replace(old, new), str(path), "exec"), module.__dict__)
    return module


def ran(goes_on, **output):
    """A runner answer in the shape that both engines read (top_level of step_runner.py): exit code 0 and an output with a status."""
    return {"status": "ok", "continue": goes_on, "exit_code": 0, "output": {"status": "ok", "continue": goes_on, **output}}


# field-1's Medium on PR 287: a file whose report has the shapes that change-review.json lacks. `listed` stops the run clean before
# start_after, so servers, plan and sets did not run. The report holds a keyed loop over items that ran (with a go_on step and a `when`
# inside), a loop over an entry after the stop, a loop and a step whose `when` names one, a step with go_on that does not continue, and
# two stops (`first` and the write). interpreter.py runs the same file (test_interpreter_py_runs_the_report_loop_file_the_same_way).
ITEMS_IN = [{"name": "a"}, {"name": "b"}]
READY, NOT_READY = ran(True, ready=True), ran(False, ready=False)
MAYBE, FIRST = ran(False, outcome="not_ready"), ran(True, seen=True)


def report_loop_doc():
    doc = copy.deepcopy(CHANGE_REVIEW)
    next(e for e in doc["parts"] if e["id"] == "listed").pop("on_false")
    doc["report"] = [
        {"id": "items", "for_each": "window.output.items", "as": "it", "key": "it.name", "do": [
            {"id": "item_check", "step": "change-review-ready", "on_false": "go_on", "in": {"item": "it"}},
            {"id": "item_note", "step": "change-note", "when": "item_check", "in": {"item": "it.name", "check": "item_check.output"}}]},
        {"id": "plan_sets", "for_each": "plan.output.sets", "as": "ps", "do": [
            {"id": "ps_note", "step": "change-note", "in": {"set": "ps"}}]},
        {"id": "plan_items", "for_each": "window.output.items", "as": "pi", "when": "plan", "do": [
            {"id": "pi_note", "step": "change-note", "in": {"item": "pi"}}]},
        {"id": "after_plan", "step": "change-verdict", "when": "plan", "in": {"plan": "plan.output"}},
        {"id": "maybe", "step": "change-samples", "on_false": "go_on", "in": {"items": "items", "plan": "plan"}},
        {"id": "first", "step": "change-review-significance", "in": {"maybe": "maybe.output", "after_plan": "after_plan"}},
        {"id": "run_report", "step": REPORT_STEP, "in": {
            "run_key": "window.output.ledger_run_key", "as_of": "window.output.as_of", "plan": "plan", "sets": "sets", "items": "items",
            "plan_sets": "plan_sets", "plan_items": "plan_items", "after_plan": "after_plan", "maybe": "maybe", "first": "first"}},
    ]
    return doc


def report_loop_answers(report=None):
    """The answers of every step that the report loop file calls, the same for both engines."""
    window = ran(True, ledger_run_key="windmill:abc", as_of="2026-03-10T12:00:00Z", window_hours=48, scheduled_for=None,
                 started_by="manual", items=ITEMS_IN)
    return {"change-review-run-window": window,
            "morning-check-list-servers": {**clean_stop("empty", "no_server"), "exit_code": 0},
            "change-review-ready": lambda body: READY if body["item"]["name"] == "a" else NOT_READY,
            "change-note": lambda body: ran(True, note=body.get("item")),
            "change-samples": MAYBE, "change-review-significance": FIRST, REPORT_STEP: report or ran(True, written=True)}


NOTE_A = ran(True, note="a")
ITEMS = {"a": {"it": {"name": "a"}, "item_check": READY, "item_note": NOTE_A},
         "b": {"it": {"name": "b"}, "item_check": NOT_READY, "item_note": None}}
# The calls after the run window, in order (the window's own body holds the engine and the execution id of each engine).
REPORT_LOOP_CALLS = [
    ("morning-check-list-servers", {"list": {"content": [{"text": {}}]}}),
    ("change-review-ready", {"item": {"name": "a"}}),
    ("change-note", {"item": "a", "check": READY["output"]}),
    ("change-review-ready", {"item": {"name": "b"}}),
    ("change-samples", {"items": ITEMS, "plan": None}),
    ("change-review-significance", {"maybe": MAYBE["output"], "after_plan": None}),
    (REPORT_STEP, {"run_key": "windmill:abc", "as_of": "2026-03-10T12:00:00Z", "plan": None, "sets": None, "items": ITEMS,
                   "plan_sets": [], "plan_items": [], "after_plan": None, "maybe": MAYBE, "first": FIRST}),
]
LISTED_STOP = {"step": "listed", "status": "empty", "outcome": "no_server"}
REPORT_FAILED = {"status": "error", "continue": False, "exit_code": 0,
                 "output": {"status": "error", "continue": False, "outcome": "not_written"}}


def copy_read_problems(flow):
    """GW37: a module of a copy of `report` (its id ends in `_at_<stop>`) runs in a run that never started, so none of its paths may
    read a module that runs only after start_run. Windmill reads such a module as nothing, with no error."""
    started = next(m for m in walk(flow["value"]["modules"]) if m["id"] == "start_run_continues")
    late = {m["id"] for m in walk(children(started))}
    return [f"{mid} reads {name} in {where}, which runs only after start_run"
            for mid, where, expr in expressions(flow) if "_at_" in mid
            for name in re.findall(r"\bresults\.([A-Za-z_][A-Za-z0-9_]*)", expr) if name in late]


class PassingChecker:
    """A checker that passes every file, so that a case reaches a refusal of the builder that the checker makes first."""

    def __init__(self, real):
        self.real = real

    def load_names(self):
        return self.real.load_names()

    def evaluate(self, doc, steps, tools):
        return []


def interpreter_run(doc, answers):
    """doc through engines/langgraph/interpreter.py with a stand-in runner that gives `answers` and Smoke's Lite answer: (the calls
    as (step, body), the stop of the state, the stop line of a failure or None). Raises ImportError without LangGraph."""
    import sqlite3

    module = load(ROOT / "engines" / "langgraph" / "interpreter.py", "interpreter_for_report_loop")
    from langgraph.checkpoint.sqlite import SqliteSaver

    calls = []

    def step(name, body, tries=1):
        calls.append((name, body))
        answer = answers[name]
        return answer(body) if callable(answer) else answer

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    graph = module.build_from(doc, "sha-1", module.MAX_BODY_BYTES)(step, lambda tool, args: {"content": [{"text": {}}]}, "t1").compile(
        checkpointer=SqliteSaver(conn))
    config = {"configurable": {"thread_id": "t1"}}
    try:
        graph.invoke({"request": {}}, config)
        failure = None
    except module.mc.StepStopped as problem:
        failure = str(problem)
    return calls, (graph.get_state(config).values or {}).get("stop"), failure


# The plants of GW37, (name, old text of workflow_flow.py, new text, the case of ReportFirstCases that must fail): each puts an old
# behaviour back.
REPORT_FIRST_PLANTS = [
    ("the old refusal of the key", "    b = Builder(doc)\n",
     '    if doc["ledger"].get("report_before_start") is True:\n        raise ValueError("report_before_start true is not built")\n'
     "    b = Builder(doc)\n", "case_a_clean_stop_runs_the_report"),
    ("a stop before start_run ends the run with no report", "on_stop=never_started if report_first else None", "on_stop=None",
     "case_a_clean_stop_runs_the_report"),
    ("the copy of the report keeps the ids of the report", "        mid += self.suffix\n", "", "case_a_clean_stop_runs_the_report"),
    ("a failure stop runs the report", "        record = b.stop_record(eid, scope, True)\n",
     "        record = b.stop_record(eid, scope, False)\n", "case_a_failure_stop_runs_no_report"),
    ("a failure of the report goes unseen", '            if report_stop:\n                given["report_stop"] = data(report_stop)\n', "",
     "case_a_failure_of_the_report_fails_the_run"),
    ("an end stop runs the report", 'on_stop(eid, scope) if on_stop and e.get("on_false", "stop") == "stop"', "on_stop(eid, scope) if on_stop",
     "case_an_end_stop_runs_no_report"),
    ("an id after the stop is read as one that ran", "        if self.not_run is None or not isinstance(text, str) or text.startswith(\"$\"):\n",
     "        if True:\n", "case_a_stop_before_start_after_reads_the_entries_after_it_as_null"),
    ("the key false builds the report copy too", 'report_first = ledger.get("report_before_start") is True and bool(doc["report"])',
     'report_first = bool(doc["report"])', "case_the_key_false_or_left_out_builds_the_flow_of_today"),
    # field-1's Medium on PR 287: the branches that only a report with loops, a `when`, go_on and two stops reaches
    ("a `when` that names an entry after the stop is read as one that ran", '        elif self.did_not_run(e.get("when"), scope):\n',
     "        elif False:\n", "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("a loop whose `when` names an entry after the stop is built as one that ran",
     'if self.did_not_run(e.get("when"), scope) or self.did_not_run(e["for_each"], scope):',
     'if self.did_not_run(e["for_each"], scope):', "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("a loop over an entry after the stop is built as one that ran",
     'if self.did_not_run(e.get("when"), scope) or self.did_not_run(e["for_each"], scope):',
     'if self.did_not_run(e.get("when"), scope):', "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("a whole body that is an entry after the stop is sent as {}",
     '                if "." not in spec:\n'
     '                    # the interpreter sends a body of null here, and a body of the runner is an object\n'
     '                    raise ValueError(f"{spec}: a whole body that is an id of parts after the stop is null, which is no body")\n',
     "", "case_a_whole_body_that_is_an_entry_after_the_stop_is_refused"),
    ("an effect in the copy is built",
     "                if self.suffix:\n"
     "                    # the checker refuses an effect in report when report_before_start is true (GW37b), so a copy holds none\n"
     "                    raise ValueError(f\"{e['id']}: an effect in the report of a run that never started is not built (GW37b)\")\n",
     "", "case_an_effect_in_the_report_is_refused_by_the_builder_too"),
    ("a stop in the copy is kept under the id of the file and not the id as made",
     '            scope.nests.append((nest["id"], arm.exports()))\n', "            scope.nests.append((nest_id, arm.exports()))\n",
     "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("the export of an arm of the copy reads the ids of the report", 'pairs = [f"{i}: results.{i}{scope.suffix}" for i in scope.defs]',
     'pairs = [f"{i}: results.{i}" for i in scope.defs]', "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("the record of a loop of the copy reads the ids of the report", 'f"{i}: results.{i}{s.suffix}" for i in do_ids',
     'f"{i}: results.{i}" for i in do_ids', "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("the keyed records of a loop of the copy read the loop of the report", "data(f\"results.{loop['id']}\")",
     'data(f"results.{loop_id}")', "case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy"),
    ("the key true with an empty report builds a copy", 'report_first = ledger.get("report_before_start") is True and bool(doc["report"])',
     'report_first = ledger.get("report_before_start") is True', "case_the_key_true_with_an_empty_report_builds_the_flow_of_the_key_false"),
]


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class ReportFirstCases(unittest.TestCase):
    """GW37 on workflows/change-review.json and copies of it, built by BUILDER or by a planted builder. Each case_ method takes the
    builder and fails with an assertion (no subtests, so that a plant's failure reaches its test)."""

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    WINDOW = ok(ledger_run_key="windmill:abc", as_of="2026-03-10T12:00:00Z", window_hours=48, scheduled_for=None, started_by="manual")

    def run_file(self, builder, doc=None, **answers):
        """The file (or a copy) built by `builder` and run with the fake runner: an empty server list, and each step answers ok unless
        `answers` names it (the ledger: started, then ok). Returns (the walk, the result of the run, the message of a failure)."""
        said = {"start_run": ok(decision="started"), "finish_run": ok(run_status="succeeded")}
        base = {"change-review-run-window": self.WINDOW, "morning-check-list-servers": ok(servers=[], rows=[]),
                "change-review-plan": ok(sets=[]), LEDGER: lambda body: said[body["call"]]}
        walk = Smoke(self.node, {**base, **answers})
        try:
            return walk, walk.modules(builder.build(doc or CHANGE_REVIEW)["value"]["modules"], {}, {}), None
        except (Stopped, RuntimeError) as problem:
            return walk, None, str(problem)

    @staticmethod
    def steps(walk):
        return [s for s, _ in walk.calls if s != LEDGER]

    @staticmethod
    def ledger_calls(walk):
        return [b["call"] for s, b in walk.calls if s == LEDGER]

    def case_a_clean_stop_runs_the_report(self, builder):
        for status in ("ok", "empty"):
            plan = clean_stop(status)
            walk, result, failure = self.run_file(builder, **{"change-review-plan": plan})
            self.assertIsNone(failure, status)
            self.assertEqual(self.steps(walk), ["change-review-run-window", "morning-check-list-servers", "change-review-plan", REPORT_STEP])
            self.assertEqual(self.ledger_calls(walk), [], status)
            self.assertEqual(result, {"stop": {"step": "plan", "status": status, "outcome": "no_change"}, "stopped": "no_change"})
            # the report gets the plan's whole answer, and null for the set loop, which did not run
            self.assertEqual(walk.calls[-1][1], {"run_key": "windmill:abc", "as_of": "2026-03-10T12:00:00Z", "plan": plan, "sets": None})

    def case_a_failure_stop_runs_no_report(self, builder):
        for status in ("error", "unavailable", "precondition", "not_collected", None):
            plan = {"error": {"message": "the runner did not answer"}} if status is None else {**clean_stop(status), "status": status}
            walk, _, failure = self.run_file(builder, **{"change-review-plan": plan})
            self.assertRegex(failure or "", f"^plan stopped the run with status {status or 'error'}")
            self.assertEqual(self.steps(walk), ["change-review-run-window", "morning-check-list-servers", "change-review-plan"], status)
            self.assertEqual(self.ledger_calls(walk), [], status)

    def case_a_failure_of_the_report_fails_the_run(self, builder):
        failed = {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "outcome": "not_written"}}
        walk, _, failure = self.run_file(builder, **{"change-review-plan": clean_stop("ok"), REPORT_STEP: failed})
        self.assertRegex(failure or "", "^run_report stopped the run with status error")
        self.assertEqual(self.steps(walk)[-1], REPORT_STEP)
        self.assertEqual(self.ledger_calls(walk), [])

    def case_an_end_stop_runs_no_report(self, builder):
        walk, result, failure = self.run_file(builder, **{"change-review-run-window": clean_stop("ok", "no_window")})
        self.assertIsNone(failure)
        self.assertEqual(self.steps(walk), ["change-review-run-window"])
        self.assertEqual(result, {"stop": {"step": "window", "status": "ok", "outcome": "no_window"}, "stopped": "no_window"})

    def case_a_stop_before_start_after_reads_the_entries_after_it_as_null(self, builder):
        doc = copy.deepcopy(CHANGE_REVIEW)
        next(e for e in doc["parts"] if e["id"] == "listed").pop("on_false")
        walk, result, failure = self.run_file(builder, doc, **{"morning-check-list-servers": clean_stop("empty", "no_server")})
        self.assertIsNone(failure)
        self.assertEqual(self.steps(walk), ["change-review-run-window", "morning-check-list-servers", REPORT_STEP])
        self.assertEqual(walk.calls[-1][1], {"run_key": "windmill:abc", "as_of": "2026-03-10T12:00:00Z", "plan": None, "sets": None})
        self.assertEqual(result["stopped"], "no_server")

    def case_the_key_false_or_left_out_builds_the_flow_of_today(self, builder):
        off, gone = copy.deepcopy(CHANGE_REVIEW), copy.deepcopy(CHANGE_REVIEW)
        off["ledger"]["report_before_start"] = False
        del gone["ledger"]["report_before_start"]
        self.assertEqual(builder.build(off), builder.build(gone))
        self.assertNotIn("_at_", json.dumps(builder.build(off)))
        walk, result, failure = self.run_file(builder, off, **{"change-review-plan": clean_stop("ok")})
        self.assertIsNone(failure)
        self.assertEqual(self.steps(walk), ["change-review-run-window", "morning-check-list-servers", "change-review-plan"])
        self.assertEqual(result, {"stop": {"step": "plan", "status": "ok", "outcome": "no_change"}, "stopped": "no_change"})
        # a run that starts is the same with the key true and false: start_run, the report, finish_run
        runs = [self.run_file(builder, one) for one in (off, CHANGE_REVIEW)]
        self.assertEqual(runs[0][0].calls, runs[1][0].calls)
        self.assertEqual(self.ledger_calls(runs[1][0]), ["start_run", "finish_run"])
        self.assertEqual(self.steps(runs[1][0])[-1], REPORT_STEP)

    def case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy(self, builder):
        doc = report_loop_doc()
        self.assertEqual(copy_read_problems(builder.build(doc)), [])
        walk, result, failure = self.run_file(builder, doc, **report_loop_answers())
        self.assertIsNone(failure)
        self.assertEqual(walk.calls[1:], REPORT_LOOP_CALLS)
        self.assertEqual(self.ledger_calls(walk), [])
        self.assertEqual(result, {"stop": LISTED_STOP, "stopped": "no_server"})
        # the write is the second stop of the report, so its failure reaches the run through the export of the arm after `first`
        walk, _, failure = self.run_file(builder, doc, **report_loop_answers(REPORT_FAILED))
        self.assertRegex(failure or "", "^run_report stopped the run with status error")
        self.assertEqual(walk.calls[1:], REPORT_LOOP_CALLS)
        self.assertEqual(self.ledger_calls(walk), [])

    def case_a_whole_body_that_is_an_entry_after_the_stop_is_refused(self, builder):
        # the checker passes it, and the interpreter sends a body of null, which is no body for the runner (open point 3 of PR 287)
        doc = report_loop_doc()
        next(e for e in doc["report"] if e["id"] == "first")["in"] = "plan"
        with self.assertRaisesRegex(ValueError, "plan: a whole body that is an id of parts after the stop is null"):
            builder.build(doc)

    def case_an_effect_in_the_report_is_refused_by_the_builder_too(self, builder):
        doc = report_loop_doc()
        doc["report"].insert(6, {"id": "first_claim", "effect": {"key": "window.output.ledger_run_key", "around": ["first"],
                                                                  "stale_after_seconds": 300, "stops": {"already_done": "done", "in_progress": "busy"}}})
        with self.assertRaisesRegex(ValueError, "an effect in report is refused when ledger.report_before_start is true"):
            builder.build(doc)
        # the checker refuses the file first, so the builder's own refusal is reached with a checker that passes every file
        real = builder.checker
        builder.checker = lambda: PassingChecker(real())
        try:
            with self.assertRaisesRegex(ValueError, "^first: an effect in the report of a run that never started is not built"):
                builder.build(doc)
        finally:
            builder.checker = real

    def case_the_key_true_with_an_empty_report_builds_the_flow_of_the_key_false(self, builder):
        on, off = copy.deepcopy(CHANGE_REVIEW), copy.deepcopy(CHANGE_REVIEW)
        for doc in (on, off):
            doc["report"] = []
            del doc["ledger"]["report"]
        off["ledger"]["report_before_start"] = False
        self.assertEqual(builder.build(on), builder.build(off))
        self.assertNotIn("_at_", json.dumps(builder.build(on)))

    def test_a_clean_stop_at_start_after_runs_the_report_with_no_start_run_and_no_finish_run(self):
        self.case_a_clean_stop_runs_the_report(BUILDER)

    def test_a_failure_stop_at_start_after_runs_no_report_and_no_ledger_call(self):
        self.case_a_failure_stop_runs_no_report(BUILDER)

    def test_a_failure_of_the_report_of_a_run_that_never_started_fails_the_run(self):
        self.case_a_failure_of_the_report_fails_the_run(BUILDER)

    def test_an_end_stop_before_start_run_ends_the_run_with_no_report(self):
        self.case_an_end_stop_runs_no_report(BUILDER)

    def test_a_stop_before_start_after_runs_the_report_and_reads_the_entries_after_the_stop_as_null(self):
        self.case_a_stop_before_start_after_reads_the_entries_after_it_as_null(BUILDER)

    def test_report_before_start_false_or_left_out_keeps_the_flow_of_today(self):
        self.case_the_key_false_or_left_out_builds_the_flow_of_today(BUILDER)

    def test_a_report_with_a_keyed_loop_two_skipped_loops_a_go_on_step_and_two_stops_runs_in_the_copy(self):
        self.case_a_report_with_loops_and_a_go_on_step_runs_in_the_copy(BUILDER)

    def test_a_whole_body_that_is_an_entry_after_the_stop_is_refused_by_the_builder(self):
        self.case_a_whole_body_that_is_an_entry_after_the_stop_is_refused(BUILDER)

    def test_an_effect_in_the_report_is_refused_by_the_checker_and_by_the_builder(self):
        self.case_an_effect_in_the_report_is_refused_by_the_builder_too(BUILDER)

    def test_the_key_true_with_an_empty_report_builds_the_flow_of_the_key_false(self):
        self.case_the_key_true_with_an_empty_report_builds_the_flow_of_the_key_false(BUILDER)

    def test_interpreter_py_runs_the_report_loop_file_the_same_way(self):
        # the same file and answers through engines/langgraph/interpreter.py: the calls that the case pins, and the same two ends
        try:
            calls, stop, failure = interpreter_run(report_loop_doc(), report_loop_answers())
        except ImportError as problem:
            self.skipTest(f"LangGraph is not installed here ({problem})")
        self.assertIsNone(failure)
        self.assertEqual(calls[1:], REPORT_LOOP_CALLS)
        self.assertEqual(stop, LISTED_STOP)
        calls, stop, failure = interpreter_run(report_loop_doc(), report_loop_answers(REPORT_FAILED))
        self.assertRegex(failure or "", "^Stopped at run_report: ")
        self.assertEqual(calls[1:], REPORT_LOOP_CALLS)
        self.assertEqual(stop, {"step": "run_report", "status": "error", "outcome": "not_written"})

    def test_plant_each_defect_of_report_before_start_fails_its_case(self):
        for name, old, new, case in REPORT_FIRST_PLANTS:
            with self.subTest(plant=name):
                builder = planted_builder(old, new)
                with self.assertRaises(Exception, msg=f"{case} passes with the plant: {name}"):
                    getattr(self, case)(builder)


# GW28 and GW29 of #243: a check that refused an answer, then an answer whose check did not run for its size or got no answer,
# then the cancel of the deadline job. The 413 of the runner is the answer that GW29 gives it, with its marker.
CHECK_REFUSED = {"status": "ok", "continue": False,
                 "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["test: the signature does not verify"]}}
RUNNER_413 = {"status": "error", "continue": False, "refused": "body_too_large",
              "error": "the body is over 20000 bytes (max_body_bytes of the runner config)"}
NO_ANSWER = {"status": "error", "continue": False, "error": "the runner did not answer: TimeoutError"}
CANCEL = {"error": {"name": "SuspendedDisapproved", "message": "test: the deadline job"}}
# The plants of the size rule, (name, script, old text, new text): each puts an old reading back and must fail a size case.
SIZE_PLANTS = [
    ("decide takes the round of an answer refused for its size", "decide_input.py", ' and r.get("checked") is True', ""),
    ("the 413 of the runner read as a check", "wait_end.py", 'check.get("refused") != TOO_LARGE', "True"),
    ("the refusal of runner_step.py read as a check", "wait_end.py", 'output.get("outcome") == TOO_LARGE', "False"),
    ("every answer with no output read as no check", "wait_end.py",
     'return check.get("refused") != TOO_LARGE and not (isinstance(output, dict) and output.get("outcome") == TOO_LARGE)',
     'return isinstance(output, dict) and output.get("outcome") != TOO_LARGE'),
]


class ScriptCases(unittest.TestCase):
    """The small scripts that only the built flow runs, each one with the answers that its rules give (M3 of PR 207: a change to
    the status words, the stop that wins, the key of a record or the end of a wait round must fail one of these)."""
    stop_record = load(FLOW_DIR / "stop_record.py", "stop_record_script")
    first_stop = load(FLOW_DIR / "first_stop.py", "first_stop_script")
    loop_collect = load(FLOW_DIR / "loop_collect.py", "loop_collect_script")
    loop_record = load(FLOW_DIR / "loop_record.py", "loop_record_script")
    decide_input = load(FLOW_DIR / "decide_input.py", "decide_input_script")
    wait_end = load(FLOW_DIR / "wait_end.py", "wait_end_script")
    GOOD = {"output": {"resume": True, "jwt_payload": {"sub": "x"}, "status": "ok", "reasons": []}}

    def test_a_stop_record_reads_the_status_and_the_outcome_of_the_answer_and_reads_error_for_no_status(self):
        main = sent(self.stop_record.main, 1, 4)
        self.assertEqual(main("s", None), {"stop": {"step": "s", "status": "error", "outcome": None}, "stopped": None})
        self.assertEqual(main("s", {"status": "empty", "output": {"outcome": "no_window"}}),
                         {"stop": {"step": "s", "status": "empty", "outcome": "no_window"}, "stopped": "no_window"})
        self.assertEqual(main("s", {"status": ["ok"], "output": {"outcome": 3}})["stop"], {"step": "s", "status": "error", "outcome": None})
        self.assertEqual(main("s", {"status": "ok", "output": "text"})["stop"]["outcome"], None)

    def test_a_stop_record_that_raises_for_a_failed_stop_only_names_the_status_and_the_outcome(self):
        main = sent(self.stop_record.main, 1, 4)
        with self.assertRaisesRegex(RuntimeError, r"^s stopped the run with status error, outcome why$"):
            main("s", {"status": "error", "output": {"outcome": "why"}}, True)
        with self.assertRaisesRegex(RuntimeError, r"^s stopped the run with status refused$"):
            main("s", {"status": "refused"}, True)
        for status in ("ok", "empty"):
            self.assertEqual(main("s", {"status": status}, True)["stop"]["status"], status)
        self.assertEqual(main("s", {"status": "error"}, False)["stop"]["status"], "error")

    def test_first_stop_gives_the_first_failure_else_the_first_clean_stop_and_fails_for_any_status_but_ok_or_empty(self):
        # GW23 (#222): a failure of report replaces a clean stop of parts, and nothing replaces a failure.
        main = sent(self.first_stop.main, 0, 1, 2)
        parts, report = {"step": "a", "status": "ok"}, {"step": "b", "status": "error"}
        self.assertEqual(main(parts, report, {"status": "ok"}),
                         {"stop": report, "failed": True, "message": "b stopped the run with status error", "report": {"status": "ok"}})
        later_clean = {"step": "c", "status": "empty"}
        self.assertEqual(main(parts, later_clean)["stop"], parts)
        self.assertEqual(main(parts, later_clean)["failed"], False)
        early_failure = {"step": "d", "status": "timeout"}
        self.assertEqual(main(early_failure, report)["stop"], early_failure)
        self.assertEqual(main(early_failure, later_clean)["stop"], early_failure)
        self.assertEqual(main(None, report, None), {"stop": report, "failed": True, "message": "b stopped the run with status error",
                                                    "report": None})
        self.assertEqual(main("x", {"step": "c", "status": "empty"}, ["not", "an", "object"])["failed"], False)
        self.assertEqual(main({"step": "d"}, None)["failed"], True)
        self.assertEqual(main(None, None), {"stop": None, "failed": False, "message": None, "report": None})

    def test_loop_collect_writes_a_key_that_is_not_text_as_its_json_text(self):
        main = sent(self.loop_collect.main, 0)
        records = [{"v": {"id": 5}}, {"v": {"id": True}}, {"v": {"id": None}}, {"v": {"id": "t"}}]
        self.assertEqual(list(main(records, "v.id")), ["5", "true", "null", "t"])

    REFERENCE = "$var:f/lab/step_runner_key"

    @staticmethod
    def worker_resolves(value, depth=0):
        """A stand-in for the worker that replaces a string of the form of a reference in the arguments of a job, at the top level,
        inside an object and inside a list."""
        if isinstance(value, str):
            return "<resolved>" if value.startswith(("$var:", "$res:")) else value
        if isinstance(value, dict):
            return {k: ScriptCases.worker_resolves(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [ScriptCases.worker_resolves(v, depth + 1) for v in value]
        return value

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow")
    def test_a_collected_string_in_the_form_of_a_reference_reaches_a_script_unchanged_as_data(self):
        node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(node.stdin.close)
        walk = Walk(node, None)
        set_fields = load(FLOW_DIR / "set_fields.py", "set_fields_script")
        for expr, want in [("flow_input.text", self.REFERENCE), ("({ inner: flow_input.text, list: [flow_input.text] })",
                                                                 {"inner": self.REFERENCE, "list": [self.REFERENCE]})]:
            with self.subTest(expr=expr):
                text = walk.js("m", BUILDER.data(expr)["expr"], {}, {"text": self.REFERENCE})
                self.assertEqual(self.worker_resolves(text), text)
                self.assertEqual(set_fields.main(**self.worker_resolves({"value": text})), want)
        # the same string as an object argument is replaced by the worker: the flow never gives one
        self.assertNotEqual(self.worker_resolves({"inner": self.REFERENCE}), {"inner": self.REFERENCE})

    def test_each_computed_input_of_a_script_module_is_one_json_text(self):
        for doc_name in ("morning-check", "change-review", "oncall"):
            flow = BUILDER.build(json.loads((ROOT / "workflows" / f"{doc_name}.json").read_text(encoding="utf-8")))
            for m in walk(flow["value"]["modules"]):
                for name, t in transforms(m).items():
                    if t["type"] == "javascript":
                        self.assertTrue(t["expr"].startswith("JSON.stringify(") and t["expr"].endswith(")"), (doc_name, m["id"], name))

    def test_loop_collect_keys_the_records_by_a_dotted_path_and_collects_one_answer(self):
        main = sent(self.loop_collect.main, 0)
        one, two = {"v": {"id": "a"}, "s": 1}, {"v": {"id": "b"}, "s": 2}
        self.assertEqual(main([one, two], "v.id"), {"a": one, "b": two})
        self.assertEqual(main([one, two], "v.id", "s"), {"a": 1, "b": 2})
        self.assertEqual(main([one, two], None, "s"), [1, 2])
        self.assertEqual(main([one, two]), [one, two])
        self.assertEqual(main(None, "v.id"), {})
        self.assertEqual(main(None), [])
        self.assertEqual(main([{"v": {"id": 7}}, {"v": 5}, {"w": 1}], "v.id"), {"7": {"v": {"id": 7}}, "null": {"w": 1}})

    def test_a_loop_record_holds_the_item_and_the_answer_of_each_id_in_order_and_null_for_a_step_that_did_not_run(self):
        record = sent(self.loop_record.main, 1, 3)("v", {"id": 1}, ["a", "b"], {"a": 5, "z": 9})
        self.assertEqual(record, {"v": {"id": 1}, "a": 5, "b": None})
        self.assertEqual(list(record), ["v", "a", "b"])
        self.assertEqual(sent(self.loop_record.main, 1, 3)("v", 1, ["a"]), {"v": 1, "a": None})

    def test_decide_input_takes_the_check_of_the_last_call_and_the_rest_of_the_last_round(self):
        main = sent(self.decide_input.main, 0)
        with self.assertRaisesRegex(RuntimeError, "made no round"):
            main([])
        called = {"came_in": True, "checked": True, "resume_check": {"resume": False}, "resume_url": "u1"}
        woke = {"came_in": False, "resumed": False, "deadline_passed": True, "requests": ["r"], "jwt_payload": {"a": 1},
                "authorization": "Bearer x", "resume_check": {"resume": None}, "resume_url": "u2"}
        self.assertEqual(main([called, woke]), {"body": {"requests": ["r"], "jwt_payload": {"a": 1}, "authorization": "Bearer x",
                                                          "resume_check": {"resume": False}, "wait_ran_out": True}, "resume_url": "u2"})
        self.assertIsNone(main([woke])["body"]["resume_check"])
        self.assertIsNone(main([dict(called, came_in="yes")])["body"]["resume_check"])
        self.assertIsNone(main([dict(called, checked=False)])["body"]["resume_check"])
        self.assertIsNone(main([dict(called, checked="yes")])["body"]["resume_check"])
        self.assertFalse(main([dict(woke, resumed=True)])["body"]["wait_ran_out"])
        self.assertFalse(main([dict(woke, deadline_passed=False)])["body"]["wait_ran_out"])
        self.assertFalse(main([dict(woke, deadline_passed="yes")])["body"]["wait_ran_out"])

    def test_wait_end_resumes_on_a_check_that_says_resume_and_gives_the_authorization_of_the_token(self):
        main = sent(self.wait_end.main, 0, 1, 2, 3, 4)
        end = main({"token": "aaa.bbb.ccc"}, self.GOOD, ["r"], "u", "2999-01-01T00:00:00Z")
        self.assertEqual(end, {"resumed": True, "answered": True, "came_in": True, "checked": True, "resume_check": self.GOOD["output"],
                               "jwt_payload": {"sub": "x"}, "authorization": "Bearer aaa.bbb.ccc", "requests": ["r"],
                               "resume_url": "u", "status": "ok", "reasons": [], "deadline_passed": False})
        refused = {"output": {"resume": False, "jwt_payload": {"sub": "x"}, "status": "refused", "reasons": ["bad"]}}
        end = main({"token": "aaa.bbb.ccc"}, refused, [], None, "2999-01-01T00:00:00Z")
        self.assertEqual((end["resumed"], end["jwt_payload"], end["authorization"], end["status"], end["reasons"]),
                         (False, None, None, "refused", ["bad"]))
        self.assertFalse(main({}, {"output": {"resume": "true"}}, [], None, None)["resumed"])

    def test_wait_end_names_a_check_that_gave_no_answer_and_reads_the_status_from_the_output_then_the_check(self):
        main = sent(self.wait_end.main, 0, 1, 2, 3, 4)
        for check, reasons, status in [({"error": "boom"}, ["boom"], "error"), ("none", ["approval-check-resume gave no answer"], "error"),
                                       ({"status": "empty"}, ["approval-check-resume gave no answer"], "empty"),
                                       ({"status": "error", "output": {"status": "ok"}}, ["approval-check-resume gave no answer"], "ok"),
                                       ({"status": "empty", "output": {}}, ["approval-check-resume gave no answer"], "empty")]:
            with self.subTest(check=check):
                end = main({}, check, [], None, None)
                self.assertEqual((end["reasons"], end["status"], end["resumed"]), (reasons, status, False))
        self.assertIsNone(main({}, {"error": "boom"}, [], None, None)["resume_check"])

    def test_wait_end_reads_a_token_of_three_parts_from_a_body_or_the_text_of_one_and_refuses_any_other_body(self):
        main = sent(self.wait_end.main, 0, 1, 2, 3, 4)
        for body, answered in [({"token": "aaa.bbb.ccc"}, True), ('{"token": "aaa.bbb.ccc"}', True), ({"token": "aaa.bbb"}, False),
                               ({"token": "aaa.bbb.ccc.ddd"}, False), ({"token": 12}, False), ({"token": "a b.c.d"}, False),
                               ("not json", False), (["aaa.bbb.ccc"], False), (None, False)]:
            with self.subTest(body=body):
                self.assertIs(main(body, {}, [], None, None)["answered"], answered)
        # JSON nested too deep raises RecursionError, which is a refused body and not the end of the run (M1 of PR 207)
        self.assertIs(main("[" * 200000, {}, [], None, None)["answered"], False)

    def test_wait_end_tells_a_failed_call_from_an_answer_and_a_passed_wait_until_from_one_to_come(self):
        main = sent(self.wait_end.main, 0, 1, 2, 3, 4)
        for body, came in [({"error": {"message": "x"}}, False), ({"error": "text"}, True), ({}, True), ("{}", True)]:
            with self.subTest(body=body):
                self.assertIs(main(body, {}, [], None, None)["came_in"], came)
        for until, passed in [("2000-01-01T00:00:00Z", True), ("2999-01-01T00:00:00Z", False), ("not a time", False), (None, False)]:
            with self.subTest(until=until):
                self.assertIs(main({}, {}, [], None, until)["deadline_passed"], passed)

    def size_problems(self, wait_end, decide_input):
        """What decide gets after the rounds of GW28, through wait_end.py and decide_input.py: the refused check when the next
        answer was refused for its size before its check ran, and null when the next check got no answer. The refusal of the
        flow's own limit is the answer of runner_step.py itself."""
        not_sent = load(FLOW_DIR / "runner_step.py", "runner_step_of_the_size_cases").main(
            "approval-check-resume", {"authorization": None, "body": dict(SIGNED, pad="x" * 100), "requests": ["r"]}, "unused", "k",
            max_body_bytes=50)
        later, past = "2999-01-01T00:00:00Z", "2000-01-01T00:00:00Z"
        problems = []
        for name, second, want in (("not sent for the limit of the flow", not_sent, CHECK_REFUSED["output"]),
                                   ("refused by the runner with a 413", RUNNER_413, CHECK_REFUSED["output"]),
                                   ("a check with no answer", NO_ANSWER, None)):
            rounds = [sent(wait_end.main, 0, 1, 2, 3, 4)(SIGNED, CHECK_REFUSED, ["r"], "u1", later), sent(wait_end.main, 0, 1, 2, 3, 4)(SIGNED, second, ["r"], "u2", later),
                      sent(wait_end.main, 0, 1, 2, 3, 4)(CANCEL, CHECK_REFUSED, ["r"], "u3", past)]
            got = sent(decide_input.main, 0)(rounds)["body"]
            if (got["resume_check"], got["jwt_payload"], got["authorization"], got["wait_ran_out"]) != (want, None, None, True):
                problems.append(f"{name}: decide gets {got}")
        return problems

    def test_decide_input_keeps_the_check_before_an_answer_refused_for_its_size_and_null_after_a_check_with_no_answer(self):
        self.assertEqual(self.size_problems(self.wait_end, self.decide_input), [])
        self.assertIs(sent(self.wait_end.main, 0, 1, 2, 3, 4)(SIGNED, RUNNER_413, [], None, None)["checked"], False)
        self.assertIs(sent(self.wait_end.main, 0, 1, 2, 3, 4)(SIGNED, NO_ANSWER, [], None, None)["checked"], True)
        self.assertIs(sent(self.wait_end.main, 0, 1, 2, 3, 4)(SIGNED, "none", [], None, None)["checked"], True)

    def test_plant_each_defect_of_the_size_rule_fails_a_size_case(self):
        for name, file, old, new in SIZE_PLANTS:
            with self.subTest(plant=name):
                scripts = {"wait_end.py": self.wait_end, "decide_input.py": self.decide_input}
                scripts[file] = planted(FLOW_DIR / file, (old, new))
                self.assertTrue(self.size_problems(scripts["wait_end.py"], scripts["decide_input.py"]), f"no case fails on: {name}")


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

    def test_push_pushes_every_file_of_workflows_and_a_workflow_file_alone_when_one_is_named(self):
        # #148 part 9: the flows of the push are the built flows of workflows/*.json, and no flow.json is read.
        every = dict(PUSH.flows())
        files = sorted((ROOT / "workflows").glob("*.json"))
        self.assertEqual(len(every), len(files))
        self.assertIn("f/lab/oncall", every)
        self.assertEqual(every["f/lab/morning_check"]["value"], PUSH.resolve_inline(self.FLOW, FLOW_DIR)["value"])
        self.assertEqual(list(dict(PUSH.flows(WORKFLOW_FILE))), ["f/lab/morning_check"])
        out = io.StringIO()
        self.assertEqual(PUSH.main(["push", "--workflow", str(WORKFLOW_FILE), "--dry-run"], out), 0)
        self.assertIn("flow     f/lab/morning_check (", out.getvalue())
        self.assertNotIn("oncall", out.getvalue())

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
        for expr in ["results.a?.output?.continue === true", "results.run_stop?.failed === true",
                     "results.a === null || results.a?.output?.continue === true"]:
            self.assertEqual(BUILDER.branch_problems(expr), [], expr)
        for expr in ["results.a?.continue", "results.a?.continue == true", "results.a?.continue === true && results.b?.c === true",
                     "results.a.continue === true", "Array.isArray(results.a)"]:
            self.assertNotEqual(BUILDER.branch_problems(expr), [], expr)

    def test_a_loop_in_a_stopped_item_and_a_stop_before_a_when_are_refused_by_the_builder(self):
        doc = copy.deepcopy(DOC)
        next(e for e in doc["parts"] if e["id"] == "variants_input").pop("on_false")
        doc["parts"][doc["parts"].index(next(e for e in doc["parts"] if e["id"] == "variants_input"))]["when"] = "build"
        # a step with when and a stop is built since part 8b step 2: its stop test goes on for a skip (null) and for a continue
        self.assertIn(" === null || ", json.dumps(BUILDER.build(doc)))
        doc = copy.deepcopy(DOC)
        doc["parts"][1]["id"] = "decide"
        with self.assertRaises(ValueError):
            BUILDER.build(doc)

    def test_the_builder_refuses_a_file_the_checker_refuses_with_the_reason_of_the_checker_and_a_manual_run_input_named_iter(self):
        # #222: a ledger.report that is a path (GW22a), and a duplicate id, which the builder's own check words differently.
        check = load(ROOT / "components" / "workflow-spec" / "check_workflow.py", "check_workflow_for_the_builder_test")
        names = check.load_names()
        for report in ("write.output", "window", "$now", "nothing"):
            doc = copy.deepcopy(DOC)
            doc["ledger"]["report"] = report
            reasons = check.evaluate(doc, *names)
            self.assertEqual(len(reasons), 1, report)
            with self.assertRaises(ValueError) as raised:
                BUILDER.build(doc)
            self.assertIn(reasons[0], str(raised.exception))
        doc = copy.deepcopy(DOC)
        doc["parts"][1]["id"] = "window"
        reasons = check.evaluate(doc, *names)
        self.assertTrue(reasons)
        with self.assertRaises(ValueError) as raised:
            BUILDER.build(doc)
        self.assertIn(reasons[0], str(raised.exception))
        # flow_input.iter is the item of a loop, so $run.iter is no input of the run
        # (the checker refuses $run.iter for a file whose input does not list iter, so the input lists it here)
        doc = copy.deepcopy(DOC)
        doc["input"] = list(doc.get("input", [])) + ["iter"]
        next(e for e in doc["parts"] if e["id"] == "window")["in"]["rerun"] = "$run.iter"
        with self.assertRaisesRegex(ValueError, "named iter"):
            BUILDER.build(doc)

    def test_the_built_flow_of_the_change_review_keeps_the_rules_and_its_report_copy_reaches_report(self):
        # GW37 (#148, #147 part 9b): workflows/change-review.json sets report_before_start. It has no approval, so no wait rule.
        flow, report = BUILDER.build(CHANGE_REVIEW), CHANGE_REVIEW["report"][0]["id"]
        rules = (module_problems(flow, CHANGE_REVIEW) + call_problems(flow, CHANGE_REVIEW) + transform_problems(flow) + loop_problems(flow)
                 + stop_problems(flow, report) + finish_problems(flow) + continue_problems(flow) + setting_problems(flow)
                 + whole_body_problems(flow, CHANGE_REVIEW) + now_problems(flow, CHANGE_REVIEW) + ledger_stop_problems(flow)
                 + identity_problems(flow))
        self.assertEqual(rules, [])
        self.assertIn(f"{report}_at_plan", ids_of(flow))
        self.assertEqual(len(ids_of(flow)), len(list(walk(flow["value"]["modules"]))))  # each module id is one name in the flow

    def test_the_builder_refuses_a_constant_that_is_not_finite_and_a_body_key_that_sets_a_prototype(self):
        for bad in (float("nan"), float("inf")):
            doc = copy.deepcopy(DOC)
            next(e for e in doc["parts"] if e["id"] == "window")["in"]["rerun"] = {"value": bad}
            with self.assertRaises(ValueError):
                BUILDER.build(doc)
        doc = copy.deepcopy(DOC)
        next(e for e in doc["parts"] if e["id"] == "window")["in"]["__proto__"] = "$run.rerun"
        with self.assertRaisesRegex(ValueError, "plain name"):
            BUILDER.build(doc)

    def push_with(self, doc, *flags):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "workflow.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(doc, handle)
            out = io.StringIO()
            code = PUSH.main(["push", "--workflow", path, *flags], out)
        return code, out.getvalue()

    def test_push_says_why_a_file_cannot_be_built_and_gives_a_new_name_a_flow_of_its_own(self):
        doc = copy.deepcopy(DOC)
        doc["input"] = list(doc.get("input", [])) + ["iter"]
        code, text = self.push_with(doc, "--print")
        self.assertEqual(code, 1)
        self.assertIn("cannot be built", text)
        self.assertIn("named iter", text)
        self.assertNotIn("Traceback", text)
        doc = copy.deepcopy(DOC)
        doc["workflow"] = "no-such-flow"
        # a name that Windmill does not have yet is a new flow, with no schedule
        code, text = self.push_with(doc, "--dry-run")
        self.assertEqual(code, 0, text[:300])
        self.assertIn("flow     f/lab/no_such_flow (", text)
        self.assertNotIn("schedule f/lab/no_such_flow", text)

    def test_the_engine_run_script_gives_the_execution_id_the_resume_url_the_run_key_and_the_time(self):
        keys = {"WM_ROOT_FLOW_JOB_ID": "ab12-cd34-ef56", "WM_BASE_URL": "base", "WM_WORKSPACE": "lab"}
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update(keys)
        try:
            built = load(FLOW_DIR / "engine_run.py", "engine_run_built").main()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # the two values of the built script's engine_run.py (#148 part 9 step 2b)
        self.assertEqual(built["execution_id"], "ab12cd34ef56")
        self.assertEqual(built["resume_url"], "base/api/w/lab/jobs_u/flow/resume_suspended/ab12-cd34-ef56")
        self.assertEqual(built["run_key"], "windmill:ab12cd34ef56")
        self.assertRegex(built["run_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_the_path_rule_takes_a_whole_body_that_ends_in_an_empty_object(self):
        self.assertEqual(BUILDER.plain_problems("results.a?.output?.gate_input ?? {}"), [])
        self.assertNotEqual(BUILDER.plain_problems("results.a?.output?.gate_input ?? { x: 1 }"), [])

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

    def first_requests(self, flow):
        """The requests of the first build, as the wait reads them: the `first` input of wait_for_approval holds the path."""
        first = transforms(find(flow, "wait_for_approval"))["first"]["expr"]
        return re.search(r"requests: ([^,]+\?\.output\?\.requests)", first).group(1)

    def test_plant_a_wait_that_goes_on_after_its_last_try_is_caught_by_the_wait_rule(self):
        self.assertTrue(self.planted(lambda f: find(f, "wait_for_approval").update(continue_on_error=True), wait_problems))

    def test_a_wait_with_continue_on_error_false_has_no_problem(self):
        self.assertEqual(self.planted(lambda f: find(f, "wait_for_approval").update(continue_on_error=False), wait_problems), [])

    def test_plant_check_resume_given_the_requests_of_the_first_build_is_caught_by_the_wait_rule(self):
        def first(flow):
            body = transforms(find(flow, "check_resume"))["body"]
            body["expr"] = body["expr"].replace("results.wait_for_approval?.requests", self.first_requests(flow))
        self.assertTrue(self.planted(first, wait_problems))

    def test_plant_wait_end_given_the_requests_of_the_first_build_is_caught_by_the_wait_rule(self):
        def first(flow):
            transforms(find(flow, "wait_end"))["requests"]["expr"] = self.first_requests(flow)
        self.assertTrue(self.planted(first, wait_problems))

    def test_plant_wait_end_reading_requests_old_is_caught_by_the_wait_rule(self):
        def old(flow):
            transforms(find(flow, "wait_end"))["requests"]["expr"] = "results.wait_for_approval?.requests_old"
        self.assertTrue(self.planted(old, wait_problems))

    def test_plant_wait_end_given_the_link_of_the_run_is_caught_by_the_wait_rule(self):
        def run_link(flow):
            transforms(find(flow, "wait_end"))["resume_url"]["expr"] = "results.engine_run?.output?.resume_url"
        self.assertTrue(self.planted(run_link, wait_problems))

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

    def test_plant_a_branch_on_the_top_level_continue_is_caught_by_the_continue_rule(self):
        branches = [m["id"] for m in walk(self.FLOW["value"]["modules"]) if m["value"]["type"] == "branchone"
                    and "continue" in m["value"]["branches"][0]["expr"]]
        self.assertGreater(len(branches), 5)
        for mid in branches:
            def top_level(flow, mid=mid):
                branch = find(flow, mid)["value"]["branches"][0]
                branch["expr"] = branch["expr"].replace("?.output?.continue", "?.continue")
            with self.subTest(branch=mid):
                self.assertTrue(self.planted(top_level, continue_problems))

    def test_plant_a_list_servers_call_with_no_is_error_fails_is_caught_by_the_setting_rule(self):
        self.assertEqual(transforms(find(self.FLOW, "list"))["is_error_fails"], {"type": "static", "value": True})
        self.assertTrue(self.planted(lambda f: transforms(find(f, "list")).pop("is_error_fails"), setting_problems))
        self.assertTrue(self.planted(lambda f: transforms(find(f, "blocking")).update(is_error_fails={"type": "static", "value": True}),
                                     setting_problems))

    def test_plant_a_timeout_and_a_credential_that_differ_are_caught_by_the_setting_rule(self):
        # the table of settings is the built flow's: a call whose timeout or variable is another is a call to look at
        self.assertEqual(transforms(find(self.FLOW, "window"))["timeout_seconds"], {"type": "static", "value": 60})
        self.assertTrue(self.planted(lambda f: transforms(find(f, "list")).update(timeout_seconds={"type": "static", "value": 61}),
                                     setting_problems))
        self.assertTrue(self.planted(lambda f: transforms(find(f, "window")).update(timeout_seconds={"type": "static", "value": 330}),
                                     setting_problems))
        self.assertTrue(self.planted(lambda f: transforms(find(f, "window")).update(runner_key={"type": "static", "value": "$var:f/lab/lite_mcp_token"}),
                                     setting_problems))

    def test_plant_a_whole_body_with_no_default_is_caught_by_the_whole_body_rule(self):
        def bare(flow):
            body = transforms(find(flow, "gate"))["body"]
            body["expr"] = body["expr"][:-len(" ?? {}")]
        self.assertTrue(self.planted(bare, lambda f: whole_body_problems(f, DOC)))

    def test_plant_a_now_from_the_clock_of_the_run_is_caught_by_the_now_rule(self):
        self.assertIn("approvals_now", ids_of(self.FLOW))

        def run_clock(flow):
            body = transforms(find(flow, "approvals"))["body"]
            body["expr"] = body["expr"].replace("results.approvals_now?.now", "results.engine_run?.run_at")
        self.assertTrue(self.planted(run_clock, lambda f: now_problems(f, DOC)))

        def rebuild(flow):
            body = transforms(find(flow, "wait_for_approval"))["rebuild"]
            body["expr"] = body["expr"].replace("results.approvals_now?.now", "results.engine_run?.run_at")
        self.assertTrue(self.planted(rebuild, lambda f: now_problems(f, DOC)))

    def test_plant_a_ledger_stop_that_does_not_raise_is_caught_by_the_ledger_stop_rule(self):
        for mid in ("start_run_stopped", "finish_run_stopped"):
            def goes_on(flow, mid=mid):
                transforms(find(flow, mid))["raise_when_failed"]["value"] = False
            with self.subTest(stop=mid):
                self.assertTrue(self.planted(goes_on, ledger_stop_problems))

    def test_plant_a_retry_with_no_spacing_is_caught_by_the_spacing_rule(self):
        for mid in ("write", "wait_for_approval"):
            with self.subTest(module=mid):
                self.assertTrue(self.planted(lambda f, mid=mid: find(f, mid)["retry"]["constant"].update(seconds=0), spacing_problems))

    def test_plant_a_window_with_no_execution_id_is_caught_by_the_identity_rule(self):
        def none(flow):
            body = transforms(find(flow, "window"))["body"]
            body["expr"] = body["expr"].replace(", execution_id: results.engine_run?.execution_id", "")
        self.assertTrue(self.planted(none, identity_problems))

    def test_plant_a_print_that_differs_is_caught_by_the_print_rule(self):
        _, printed = printed_flow()
        changed = json.loads(printed)
        changed["summary"] = "another flow"
        self.assertTrue(print_problems(json.dumps(changed), self.FLOW))


if __name__ == "__main__":
    unittest.main()
