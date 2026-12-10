"""The Windmill flow built from workflows/morning-check.json, run against the morning-check parity rows (part 6b of #148).

    cd engines/windmill/tests && python test_workflow_rows.py

engines/windmill/workflow_flow.py builds the flow, and this file runs it here: the expressions and the branches in Node.js and the
scripts of f/lab/morning_check.flow in Python (flow_support.Walk), with the REAL steps: each runner step goes through runner_step.py
to the step runner of the case, and each Lite read through lite_call.py to the replay server of the recorded night lab-night-1
(engines/lite-replay). The case setup is the LangGraph point's own (engines/langgraph/tests/test_workflow_parity.py: SEED, the
planted stop of each id, the wait that ends with a signed answer, with two rounds, and the one that runs out): this file imports
that module and runs its run_case with the Windmill flow in the place of the graph, so no setup is copied. Windmill is not started.
Each case is compared with the same case of workflows/tests/morning-check.parity.json by GW19 (#148): the rows of each server in call
order, the run-level calls (the ledger calls, the server list, the findings build, the report) in the fixture's order, the order across
servers free; the ledger calls as {call, status}, and run_status by ledger_step.pick_run_status from the stop and the report, as the
interpreter point compares them; and the files the real steps wrote. A row body that differs by a detail that the interpreter has too
(PR 201's differences) is in INTERPRETER_DIFFERENCES of that module, and one that differs by a detail of Windmill is in
WINDMILL_DIFFERENCES here, each with its reason. A plant for each rule of the comparison must fail it.
Not run here: wait_step.py (it needs Windmill's own API; test_morning_check_flow_wait_step.py runs it against a fake of it), so the
wait is a stand-in that gives the requests and the wait_until of the build and suspends for the answer, and the Windmill clock, id and
link, which the flow reads from the job's environment. Standard library only, and the cases are skipped without node.
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import types
import unittest
from datetime import datetime
from pathlib import Path

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, inline_file, load, module, transforms

sys.path.insert(0, str(ROOT / "engines" / "langgraph" / "tests"))
import test_workflow_parity as P  # noqa: E402

BUILDER = load(ROOT / "engines" / "windmill" / "workflow_flow.py", "workflow_flow_for_rows")
DOC = json.loads(P.WORKFLOW_FILE.read_text(encoding="utf-8"))
FIXTURE = json.loads(P.FIXTURE.read_text(encoding="utf-8"))
FLOW = BUILDER.build(DOC)
MARK = "WINDMILL-WALK"
FLOW_JOB = "wmtestflow"
# The three kinds of text that the engines' own ids and links change: the ledger key of a run (windmill:<id> here, langgraph-<thread>
# there) and the resume link of the wait. They are one word on both sides.
RESUME_LINK = re.compile(re.escape("http://127.0.0.1") + r":<port>/(?:api/w/[\w-]+/jobs_u/flow/resume_suspended|langgraph/morning-check/resume)/[\w-]+")

# The row bodies that differ from the fixture because of what Windmill is, by name, in the form of INTERPRETER_DIFFERENCES:
# (step, ledger call or None, the body keys left out of both sides, the reason).
FIXTURE_LINK = "http://127.0.0.1:<port>/langgraph/morning-check/resume/"  # and the thread of the case
WINDMILL_DIFFERENCES = {
    "window-engine": ("morning-check-run-window", None, ("engine", "execution_id"),
                      "Windmill: engine is windmill and execution_id the id of the flow job (built_engine_run.py), where the hand "
                      "graph sends langgraph and the id of its thread"),
    "check-input-number-form": ("morning-check-check-input", None, (),
                                "Windmill: the body is over the limit and kept as its digest, and its text differs by the number form "
                                "(1.0 for 1 in a variant's duration) that the JavaScript of the flow gives, so it is compared by the "
                                "scalars of the digest only"),
    "check-resume-token": ("approval-check-resume", None, ("authorization", "body"),
                           "Windmill: the answer of the wait arrives as the resume body {token}, and the check gets it as body with "
                           "authorization null (wait_end.py, #148 GW16), where the hand graph sends the Authorization header and a null body"),
}
DIFFERENCES = {**P.INTERPRETER_DIFFERENCES, **WINDMILL_DIFFERENCES}


class Suspended(Exception):
    pass


class FlowRun(Walk):
    """The built flow, walked with the real scripts. A runner step goes to the proxy of the case, a Lite read to its replay server,
    and the wait suspends the walk (it runs in its own thread) until the case gives it the body of the answer."""

    def __init__(self, node, proxy_port, lite_url, ran_out):
        super().__init__(node, lite_url)
        self.proxy = f"http://127.0.0.1:{proxy_port}"
        self.ran_out = ran_out
        self.answers, self.state = queue.Queue(), queue.Queue()
        self.resume = None

    def module(self, m, results, flow_input):
        v = m["value"]
        if v["type"] == "whileloopflow":
            rounds, inner = [], dict(results)
            for _ in range(10):
                rounds.append(self.modules(v["modules"], inner, flow_input))
                last = v["modules"][-1]
                if self.js(last["id"], f"((result) => {last['stop_after_if']['expr']})(results.result)", {"result": rounds[-1]}, {}) is True:
                    break
            return rounds
        if v["type"] != "rawscript":
            return super().module(m, results, flow_input)
        given = {}
        for k, t in transforms(m).items():
            expr = t.get("expr")
            if m["id"] == "answer":
                expr = expr.replace("resume", json.dumps(self.resume))
            value = self.js(m["id"], expr, results, flow_input) if t["type"] == "javascript" else t["value"]
            given[k] = value
        try:
            return self.script(m, inline_file(m), given)
        except (Stopped, Suspended):
            raise
        except Exception as problem:
            if m.get("continue_on_error") is True:
                return {"error": {"message": str(problem)}}
            raise

    def script(self, m, file, given):
        if file == "runner_step.py":
            given = dict(given, runner_url=self.proxy, runner_key="walk-key")
            return load(FLOW_DIR / file, "runner_step_rows").main(**given)
        if file == "lite_call.py":
            return self.lite.main(given["tool"], given["arguments"], self.lite_url, "test-lite-token", 60,
                                  **{k: given[k] for k in ("is_error_fails",) if k in given})
        if file == "stop_run.py":
            raise Stopped(given["message"])
        if file == "built_engine_run.py":
            os.environ.update({"WM_ROOT_FLOW_JOB_ID": FLOW_JOB, "WM_BASE_URL": "http://127.0.0.1:1", "WM_WORKSPACE": "lab"})
        if file == "wait_step.py":
            # The stand-in: the requests and wait_until of the first build, and the link of this run's wait, then the suspend.
            first = given["first"]
            link = f"http://127.0.0.1:1/api/w/lab/jobs_u/flow/resume_suspended/{FLOW_JOB}"
            self.state.put("suspended")
            self.resume = self.answers.get()
            return {"requests": first["requests"], "resume_url": link, "wait_until": first["wait_until"]}
        module = load(FLOW_DIR / file, file[:-3] + "_rows")
        if file == "wait_end.py" and self.ran_out:
            class Late(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2999, 1, 1, tzinfo=tz)
            module.datetime = Late
        return module.main(**given)


class Case:
    """One run_case: the walks of its processes, kept by the folder of the case."""

    def __init__(self, node, flow):
        self.node, self.flow, self.flows = node, flow, {}

    def graph_args(self, d, proxy_port, lite_url, command, thread, *extra, interpreted=False):
        return [sys.executable, MARK, command, str(d), str(proxy_port), lite_url, thread, *extra]

    def run(self, argv, **kwargs):
        ran_out = len(argv) > 1 and argv[1].endswith("ran_out.py")
        if not ran_out and (len(argv) < 2 or argv[1] != MARK):
            return subprocess.run(argv, **kwargs)
        rest = argv[3:] if ran_out else argv[2:]
        command, d, port, lite_url, thread, *extra = rest
        if command == "run":
            flow = self.flows[d] = FlowRun(self.node, port, lite_url, False)
            flow_input = {"window_end": P.t.NIGHT_END}
            flow.thread = threading.Thread(target=self.walk, args=(flow, flow_input), daemon=True)
            flow.thread.start()
        else:
            flow = self.flows[d]
            if not flow.thread.is_alive():  # the run ended before the wait: there is nothing to resume
                return types.SimpleNamespace(returncode=1, stdout="{}", stderr="")
            flow.ran_out = ran_out
            approval = json.loads(Path(extra[extra.index("--approval") + 1]).read_text(encoding="utf-8"))
            flow.answers.put({"token": approval["authorization"].split(" ", 1)[1]})
        outcome = flow.state.get(timeout=900)
        return types.SimpleNamespace(returncode=0 if outcome in ("suspended", "done") else 1, stdout="{}", stderr="")

    def walk(self, flow, flow_input):
        try:
            flow.modules(self.flow["value"]["modules"], {}, flow_input)
            flow.state.put("done")
        except Stopped:
            flow.state.put("stopped")
        except Exception as problem:  # a step that failed, or an expression that threw: the run fails
            flow.state.put(f"failed: {problem}")


class Shim:
    """P.subprocess with run replaced: the processes of a graph are walks of the flow here, any other process runs."""

    def __init__(self, case):
        self.case = case

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, **kwargs):
        return self.case.run(argv, **kwargs)


def case_of(name, node, flow=FLOW):
    """The rows, files and ledger of the case `name` run through the Windmill flow."""
    _, plant, resume = next(c for c in P.plan() if c[0] == name)
    case = Case(node, flow)
    saved = (P.subprocess, P.graph_args, P.LEDGER_KEY, P.normalize)
    P.subprocess, P.graph_args = Shim(case), case.graph_args
    P.LEDGER_KEY = re.compile(r"(?:langgraph-[\w-]+|windmill[-:][\w-]+)")

    def normalize(value, folders, now, key=None):
        # The resume link of the flow's wait is written as the fixture's link, before a body is kept as its digest, so that a
        # digest of a body that holds the link is the fixture's digest.
        out = saved[3](value, folders, now, key)
        return RESUME_LINK.sub(FIXTURE_LINK + re.sub("[^a-z0-9]", "", name.lower())[:40], out) if isinstance(out, str) else out

    P.normalize = normalize
    try:
        return P.run_case(name, plant, resume, interpreted=True)
    finally:
        P.subprocess, P.graph_args, P.LEDGER_KEY, P.normalize = saved


# ---- the comparison

def unified(rows):
    return [json.loads(RESUME_LINK.sub("<resume-link>", json.dumps(r))) for r in rows]


def reduced(body, keys, digest):
    """The body of a listed row without the listed keys: the scalars of its top level when either side of the pair is a digest
    (a body over P.LIMIT is kept as its digest, and the digest has only the scalars), else the whole body."""
    kept = (body.get("scalars") or {}) if isinstance(body, dict) and "sha256" in body else body
    if digest and isinstance(kept, dict):
        kept = P.top_scalars(kept)
    return {"kept": {k: v for k, v in kept.items() if k not in keys}} if isinstance(kept, dict) else kept


WHOLE_FLOAT = re.compile(r"(?<![\d.])(\d+)\.0(?!\d)")


def number_form(text):
    """The text with a number of a zero fraction written as an integer (1.0 as 1): the expressions of the flow hand a value on through
    JSON in JavaScript, which has one number type, so a body that held 1.0 holds 1 when the step gets it, as in Windmill itself, and
    the step writes its file from that body. Both sides are read this way, in a row and in a file."""
    return WHOLE_FLOAT.sub(r"\1", text)


def is_digest(row):
    return isinstance(row.get("body"), dict) and "sha256" in row["body"]


def listed_pair(fixture_row, row, differences):
    """The two rows as the comparison reads them (P.listed_form's rule for a listed row: the body without the listed keys, every
    other key nested ones too), and the digest rule of `reduced`. All the differences that name the row's step take their keys out."""
    step = P.LEDGER_NAME if row["step"] in P.LEDGER_STEPS else row["step"]
    listed = [ks for of_step, call, ks, _why in differences.values() if of_step == step
              and (call is None or P.field(row.get("body"), "call") == call or P.field(fixture_row.get("body"), "call") == call)]
    keys = {k for ks in listed for k in ks}
    digest = is_digest(fixture_row) or is_digest(row)
    out = []
    for r in (fixture_row, row):
        body = reduced(r.get("body"), keys, digest) if listed else r.get("body")
        out.append(number_form(P.canon([r["kind"], step, body, r["status"], r["continue"], r.get("answer")])))
    return out


def order_problems(fixture_rows, rows, differences):
    """GW19, as P.order_problems: the rows of each server in call order, the run-level calls in the fixture's order, the order across
    servers free. One line for each group that differs, at its first row that differs."""
    groups = {}
    for side, items in ((0, fixture_rows), (1, rows)):
        for row in items:
            if row["step"] not in P.INTERPRETER_ONLY:
                groups.setdefault(P.server_of(row), ([], []))[side].append(row)
    problems = []
    for key in sorted(groups):
        a, b = groups[key]
        i = next((n for n, (x, y) in enumerate(zip(a, b)) if len(set(listed_pair(x, y, differences))) > 1), min(len(a), len(b)))
        if len(a) != len(b) or i < len(a):
            x = listed_pair(a[i], b[i], differences) if i < min(len(a), len(b)) else ("none", "none")
            problems.append(f"{key}: row {i + 1} (fixture {len(a)} rows, flow {len(b)}): fixture {x[0][:300]} flow {x[1][:300]}")
    return problems


def want_of(name):
    return next(c for c in FIXTURE["cases"] if c["case"] == name)


def problems_of(case, want, differences=None):
    """What differs between a case run through the flow and the fixture's case, as a list of lines."""
    differences = differences or DIFFERENCES
    fixture_rows, rows = unified(want["rows"]), unified(case["rows"])
    found = order_problems(fixture_rows, rows, differences)
    found += P.run_status_problems(fixture_rows, P.with_whole(rows, case))
    found += P.report_problems(case["_whole"])
    found += ledger_problems(case["ledger"], want["ledger"])
    found += file_problems(case["files"], want["files"])
    return found


def ledger_problems(got, want):
    """The ledger calls as {call, status} in call order (run_status is compared by run_status_problems: the ledger step picks it)."""
    key = lambda items: [(i["call"], i["status"]) for i in items]  # noqa: E731
    return [] if key(got) == key(want) else [f"ledger: fixture {key(want)}, flow {key(got)}"]


def file_problems(got, want):
    names = sorted(set(got) | set(want))
    return [f"file {n}: fixture {P.canon(want.get(n))[:200]}, flow {P.canon(got.get(n))[:200]}" for n in names
            if number_form(P.canon(got.get(n))) != number_form(P.canon(want.get(n)))]


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class RowCases(unittest.TestCase):
    cases = {}

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def ran(self, name):
        if name not in self.cases:
            self.cases[name] = case_of(name, self.node)
        return self.cases[name]

    def test_the_night_gives_the_rows_of_the_fixture(self):
        case = self.ran(P.NIGHT)
        self.assertEqual(problems_of(case, want_of(P.NIGHT)), [])
        self.assertEqual([r["exit"] for r in case["runs"]], [r["exit"] for r in want_of(P.NIGHT)["runs"]])

    def test_every_difference_of_the_table_names_a_row_of_the_night(self):
        rows = self.ran(P.NIGHT)["rows"]
        stale = [n for n, (s, call, _k, _w) in WINDMILL_DIFFERENCES.items()
                 if not any((P.LEDGER_NAME if r["step"] in P.LEDGER_STEPS else r["step"]) == s
                            and (call is None or P.field(r.get("body"), "call") == call) for r in rows)]
        self.assertEqual(stale, [])

    def test_the_order_across_servers_is_free(self):
        case = self.ran(P.NIGHT)
        across = sorted(case["rows"], key=lambda r: (P.server_of(r) != "lab-b",))
        self.assertEqual(order_problems(unified(want_of(P.NIGHT)["rows"]), unified(across), DIFFERENCES), [])

    # ---- the plants: each rule of the comparison must fail on a defect
    def test_plant_a_row_moved_within_one_server_fails(self):
        case = self.ran(P.NIGHT)
        moved = order_problems(unified(want_of(P.NIGHT)["rows"]), unified(P.moved(case["rows"], "lab-a")), DIFFERENCES)
        self.assertTrue(any(p.startswith("lab-a:") for p in moved), moved[:1])

    def test_plant_a_run_level_call_moved_fails(self):
        case = self.ran(P.NIGHT)
        moved = order_problems(unified(want_of(P.NIGHT)["rows"]), unified(P.moved(case["rows"], P.RUN_LEVEL)), DIFFERENCES)
        self.assertTrue(any(p.startswith(P.RUN_LEVEL + ":") for p in moved), moved[:1])

    def test_plant_a_body_field_changed_fails(self):
        case = self.ran(P.NIGHT)
        rows = [dict(r) for r in case["rows"]]
        r = next(r for r in rows if r["step"] == "collection-health-gate")
        r["body"] = {**r["body"], "planted": True}
        found = order_problems(unified(want_of(P.NIGHT)["rows"]), unified(rows), DIFFERENCES)
        self.assertTrue(found, "a body with one more field compared equal")

    def test_plant_a_ledger_call_dropped_fails(self):
        case = self.ran(P.NIGHT)
        rows = [r for r in case["rows"] if not (r["step"] in P.LEDGER_STEPS and P.field(r["body"], "call") == "start_run")]
        found = order_problems(unified(want_of(P.NIGHT)["rows"]), unified(rows), DIFFERENCES)
        self.assertTrue(any(p.startswith(P.RUN_LEVEL + ":") for p in found), found[:1])
        self.assertTrue(ledger_problems(case["ledger"][1:], want_of(P.NIGHT)["ledger"]))

    def test_plant_a_file_changed_fails(self):
        case = self.ran(P.NIGHT)
        name = sorted(case["files"])[0]
        files = {**case["files"], name: {"planted": True}}
        self.assertTrue(file_problems(files, want_of(P.NIGHT)["files"]))

    def test_plant_a_flow_that_sends_an_empty_body_to_the_findings_build_fails_the_night(self):
        # A defect in the flow itself, not in the rows: the run is made with the flow changed, and the comparison must catch it.
        flow = json.loads(json.dumps(FLOW))
        body = transforms(module(flow, "build"))["body"]
        self.assertNotEqual(body["expr"], "({})", "the plant changed nothing")
        body["expr"] = "({})"
        case = case_of(P.NIGHT, self.node, flow)
        self.assertTrue(problems_of(case, want_of(P.NIGHT)), "a flow with an empty body for the findings build compared equal")

    def test_plant_each_difference_taken_out_of_the_table_fails(self):
        case = self.ran(P.NIGHT)
        for name in DIFFERENCES:
            fewer = {k: v for k, v in DIFFERENCES.items() if k != name}
            with self.subTest(difference=name):
                self.assertTrue(order_problems(unified(want_of(P.NIGHT)["rows"]), unified(case["rows"]), fewer),
                                f"{name} is listed and the rows do not need it")


def add_case(name):
    def test(self):
        case = self.ran(name)
        want = want_of(name)
        self.assertEqual(problems_of(case, want), [])
        self.assertEqual([r["exit"] for r in case["runs"]], [r["exit"] for r in want["runs"]])
    setattr(RowCases, "test_case_" + re.sub("[^a-z0-9]", "_", name.lower()), test)


for _name, _plant, _resume in P.plan():
    if _name != P.NIGHT:
        add_case(_name)

if __name__ == "__main__":
    unittest.main()
