"""The Windmill flow built from workflows/morning-check.json, run against the morning-check parity rows (part 6b of #148).

    cd engines/windmill/tests && python test_workflow_rows.py

engines/windmill/workflow_flow.py builds the flow, and this file runs it here: the expressions and the branches in Node.js and the
scripts of engines/windmill/scripts in Python (flow_support.Walk), with the REAL steps: each runner step goes through runner_step.py
to the step runner of the case, and each Lite read through lite_call.py to the replay server of the recorded night lab-night-1
(engines/lite-replay). The case setup is the LangGraph point's own (engines/langgraph/tests/test_workflow_parity.py: SEED, the
planted stop of each id, the wait that ends with a signed answer, with two rounds, the one that runs out, and the two waits with an
answer refused for its size between a refused answer and the wake, GW28 and GW29 of #243): this file imports
that module and runs its run_case with the Windmill flow in the place of the graph, so no setup is copied. Windmill is not started.
Each case is compared with the same case of workflows/tests/morning-check.parity.json by GW19 (#148): the rows of each server in call
order, the run-level calls (the ledger calls, the server list, the findings build, the report) in the fixture's order, the order across
servers free; the ledger calls as {call, status}, and run_status by ledger_step.pick_run_status from the stop and the report, as the
interpreter point compares them; and the files the real steps wrote. The fixture is the interpreter's own run of the same file, so a
row body that differs by a detail of Windmill is in WINDMILL_DIFFERENCES here, each with its reason, and so is an exit code of a
process in EXIT_DIFFERENCES. A plant for each rule of
the comparison must fail it. In the two size cases decide must get the check of the refused answer. Also compared: the walk of
each case ran the flow's own scripts (a case that run_case started another way fails), every ledger call carries the flow job's run
key, and the stop of finish_run is the stop of the fixture's rows. Numbers are read by value (1 is 1.0), and text as written.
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

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, decoded, inline_file, load, module, planted, transforms

sys.path.insert(0, str(ROOT / "engines" / "langgraph" / "tests"))
import test_workflow_parity as P  # noqa: E402

BUILDER = load(ROOT / "engines" / "windmill" / "workflow_flow.py", "workflow_flow_for_rows")
DOC = json.loads(P.WORKFLOW_FILE.read_text(encoding="utf-8"))
FIXTURE = json.loads(P.FIXTURE.read_text(encoding="utf-8"))
FLOW = BUILDER.build(DOC)
# GW29 of #243: in the walk the check of the wait carries a small limit in place of the 6 MB of the built flow, as a test may build
# the flow. The answer of resume-too-large is over it, so that check is not sent. The 30000 characters of resume-runner-413 are under
# it, so that check reaches the runner, whose config refuses it with a 413. Each other body of the wait is a few kilobytes.
CHECK_LIMIT = 50_000
transforms(module(FLOW, "check_resume"))["max_body_bytes"] = {"type": "static", "value": CHECK_LIMIT}
# The body that CE 1.899.0 gives the step after the wait when the deadline job cancelled it: the end of the wait with no call.
CANCEL = {"error": {"name": "SuspendedDisapproved", "message": "test: the deadline job of the wait cancelled it"}}
# The shared cases of #243 (GW28, GW29): a refused answer, then one refused for its size (by the flow's own limit, or by a 413 of the
# runner), then the wake. Their rows run as every case of the plan does, and their own tests check what decide gets.
SIZE_CASES = ("wait-refused-too-large", "wait-refused-runner-413")
MARK = "WINDMILL-WALK"
FLOW_JOB = "wmtestflow"
RUN_KEY_STAMP = "20261210T070721Z"  # the time part of the run keys that test_plant_a_ledger_call_with_* plant
# The three kinds of text that the engines' own ids and links change: the ledger key of a run (windmill:<id> here, langgraph-<thread>
# there) and the resume link of the wait. They are one word on both sides.
RESUME_LINK = re.compile(re.escape("http://127.0.0.1") + r":<port>/(?:api/w/[\w-]+/jobs_u/flow/resume_suspended|langgraph/morning-check/resume)/[\w-]+")

# The row bodies that differ from the fixture because of what Windmill is, by name:
# (step, ledger call or None, the body keys left out of both sides, the reason).
FIXTURE_LINK = "http://127.0.0.1:<port>/langgraph/morning-check/resume/"  # and the thread of the case
_FLOAT_RECORDS = ("Windmill: the JavaScript of the flow has one number type, so a whole number that python wrote as 3.0 is 3, and a body "
                  "over P.LIMIT is kept as its digest, which differs by that form alone. No key is set aside: the flow's whole body is "
                  "made a digest again with its float leaves as floats (FLOAT_KEYS: cost_usd, and duration_vs_original of the fix tests) and "
                  "compared to the fixture's digest whole, "
                  "nested values included")
WINDMILL_DIFFERENCES = {
    "variants-input-floats": ("morning-check-variants-input", None, (), _FLOAT_RECORDS),
    "approvals-floats": ("morning-check-build-approvals", None, (), _FLOAT_RECORDS),
    "history-floats": ("morning-check-finding-history", None, (), _FLOAT_RECORDS),
    "write-floats": ("morning-check-write-report-with-ledger", None, (), _FLOAT_RECORDS),
    "fixes-records": ("morning-check-write-report", None, (), _FLOAT_RECORDS),
    "window-engine": ("morning-check-run-window", None, ("engine", "execution_id"),
                      "Windmill: engine is windmill and execution_id the id of the flow job (engine_run.py), where the "
                      "fixture's run (LangGraph) sends langgraph and the id of its thread"),
    "check-input-number-form": ("morning-check-check-input", None, (),
                                "Windmill: the body is over the limit and kept as its digest, and the JavaScript of the flow has one "
                                "number type, so the cost_usd of 0.0 that the fixture's body holds is 0 in the flow's. The flow's whole "
                                "body is made a digest again with its cost_usd leaves as floats (FLOAT_KEYS) and compared to the "
                                "fixture's digest whole, nested values included"),
    "check-resume-token": ("approval-check-resume", None, (),
                           "Windmill: the answer of the wait arrives as the resume body {token}, and the check gets it as body with "
                           "authorization null (wait_end.py, #148 GW16), where the fixture's run (LangGraph) sends 'Bearer <token>' as the "
                           "Authorization header and a null body. An answer with a body beside its token (GW29 of #243) arrives as "
                           "{token, body}, where the fixture's run sends that body. At the end of the wait with no call, CE gives the check "
                           "the cancel object of the deadline job as body (CANCEL), where the wake of the fixture's run sends a null body. "
                           "Only those forms are the same (SHAPES): the flow's row must be exactly authorization null with body {token}, "
                           "{token, body} or the cancel object, and any other authorization or body key is a difference. A body kept as "
                           "its digest is compared as the flow's whole body in the fixture's form, made a digest again"),
}
# The exit codes of a process that differ from the fixture's because of what Windmill is, by the process of run_case: (the fixture's
# exit, the walk's exit, the reason). Every other process must exit as the fixture's does.
EXIT_DIFFERENCES = {
    "resume-too-large": (1, 0, "Windmill: CE answers 201 to every call of the resume link and the flow goes on. The check of an answer "
                               "over the limit of the check is not sent, and the loop starts a new wait (GW28 of #212), so the process "
                               "ends with the wait suspended. The interpreter's run refuses an approval file over LISTEN_BODY_MAX and exits 1"),
}
# For the digest rule of the table: the keys whose whole numbers the fixture's body holds as floats (the name of a table entry to the keys).
FLOAT_KEYS = {"check-input-number-form": ("cost_usd",), "variants-input-floats": ("cost_usd",), "approvals-floats": ("cost_usd",),
              "history-floats": ("cost_usd",), "write-floats": ("cost_usd",), "fixes-records": ("duration_vs_original",)}
# A text that holds a number of a zero fraction, in the files the steps write from a body (the same JavaScript number type): the key
# that the line names and its number, not preceded or followed by a digit or a dot.
FLOAT_TEXT = re.compile(r"\b(duration_vs_original )(\d+)\.0(?![\d.])")
DIFFERENCES = dict(WINDMILL_DIFFERENCES)


class Suspended(Exception):
    pass


class FlowRun(Walk):
    """The built flow, walked with the real scripts. A runner step goes to the proxy of the case, a Lite read to its replay server,
    and the wait suspends the walk (it runs in its own thread) until the case gives it the body of the answer."""

    def __init__(self, node, proxy_port, lite_url, ran_out, scripts=None):
        super().__init__(node, lite_url)
        self.proxy = f"http://127.0.0.1:{proxy_port}"
        self.ran_out = ran_out
        self.answers, self.state = queue.Queue(), queue.Queue()
        self.resume = None
        self.ran, self.runner_calls = [], 0  # the script files that this walk ran, and how many of them called the runner
        self.scripts = scripts or {}  # a planted module in the place of the script of that name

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
        self.ran.append(file)
        if file == "runner_step.py":
            # runner_step.py sends no body over the limit of its module, so that step makes no call of the runner and no row.
            limit = given.get("max_body_bytes")
            if limit is None or len(json.dumps(decoded(m, given)["body"], ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")) <= limit:
                self.runner_calls += 1
            given = dict(given, runner_url=self.proxy, runner_key="walk-key")
            return load(FLOW_DIR / file, "runner_step_rows").main(**given)
        if file == "lite_call.py":
            return self.lite.main(given["tool"], given["arguments"], self.lite_url, "test-lite-token", 60,
                                  **{k: given[k] for k in ("is_error_fails", "answer_only") if k in given})
        if file == "stop_run.py":
            raise Stopped(decoded(m, given)["message"])
        if file == "engine_run.py":
            os.environ.update({"WM_ROOT_FLOW_JOB_ID": FLOW_JOB, "WM_BASE_URL": "http://127.0.0.1:1", "WM_WORKSPACE": "lab"})
        if file == "wait_step.py":
            # The stand-in: the requests and wait_until of the first build, and the link of this run's wait, then the suspend.
            first = decoded(m, given)["first"]
            link = f"http://127.0.0.1:1/api/w/lab/jobs_u/flow/resume_suspended/{FLOW_JOB}"
            self.state.put("suspended")
            self.resume = self.answers.get()
            return {"requests": first["requests"], "resume_url": link, "wait_until": first["wait_until"]}
        module = self.scripts.get(file) or load(FLOW_DIR / file, file[:-3] + "_rows")
        if file == "wait_end.py" and self.ran_out:
            class Late(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2999, 1, 1, tzinfo=tz)
            module.datetime = Late
        return module.main(**given)


def answer_of(approval):
    """The resume body of the walk for an approval file of run_case ({authorization, body} of the fixture's answer), and whether a
    call came in. The token of 'Bearer <token>' arrives as {token}, as sign_approval.py sends it in the body, and the answer's body
    beside it when there is one (GW29 of #243: an answer padded for its size). An answer with neither, or no approval file, is the
    wake at the end of the wait with no call, as LangGraph reads it: CE then gives the step after the wait CANCEL."""
    auth, body = approval.get("authorization"), approval.get("body")
    if auth is None and body is None:
        return CANCEL, False
    answer = {"token": auth[len("Bearer "):]} if isinstance(auth, str) and auth.startswith("Bearer ") else {}
    if body is not None:
        answer["body"] = body
    return answer, True


class Case:
    """One run_case: the walks of its processes, kept by the folder of the case."""

    def __init__(self, node, flow, scripts=None):
        self.node, self.flow, self.flows, self.scripts = node, flow, {}, scripts

    def graph_args(self, d, proxy_port, lite_url, command, thread, *extra):
        return [sys.executable, MARK, command, str(d), str(proxy_port), lite_url, thread, *extra]

    def walk_args(self, argv):
        """The arguments after the graph's own (command, folder, port, Lite, thread and the rest) of a process that is a walk of the
        flow: the argv of graph_args, or a script of the case that runs the graph's argv after its own path and the engine's folder,
        as ran_out.py does. None for any other process."""
        if len(argv) > 1 and argv[1] == MARK:
            return argv[2:]
        if len(argv) > 4 and argv[3] == "resume" and argv[4] in self.flows:
            return argv[3:]
        return None

    def run(self, argv, **kwargs):
        rest = self.walk_args(argv)
        if rest is None:
            return subprocess.run(argv, **kwargs)
        command, d, port, lite_url, thread, *extra = rest
        if command == "run":
            flow = self.flows[d] = FlowRun(self.node, port, lite_url, False, self.scripts)
            flow_input = {"window_end": P.t.NIGHT_END}
            flow.thread = threading.Thread(target=self.walk, args=(flow, flow_input), daemon=True)
            flow.thread.start()
        else:
            flow = self.flows[d]
            if not flow.thread.is_alive():  # the run ended before the wait: there is nothing to resume
                return types.SimpleNamespace(returncode=1, stdout="{}", stderr="")
            # Each process names the runner that it calls, so a process may have a runner of its own config (GW29 of #243).
            flow.proxy = f"http://127.0.0.1:{port}"
            approval = {}
            if "--approval" in extra:
                approval = json.loads(Path(extra[extra.index("--approval") + 1]).read_text(encoding="utf-8"))
            answer, came_in = answer_of(approval)
            # A script of the case around the graph (ran_out.py) reads the end of the wait as passed, and so does the wake.
            flow.ran_out = argv[1] != MARK or not came_in
            flow.answers.put(answer)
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


def case_of(name, node, flow=FLOW, direct=False, scripts=None):
    """The rows, files and ledger of the case `name` run through the Windmill flow. `direct` leaves the graph's own argv in place, so
    that run_case starts the graph (or the interpreter) as it does for the fixture: a plant of a run that did not go through the flow.
    `scripts` maps the name of a script of the flow to a planted module that the walk runs in its place."""
    _, plant, resume = next(c for c in P.plan() if c[0] == name)
    case = Case(node, flow, scripts)
    saved = (P.subprocess, P.graph_args, P.LEDGER_KEY, P.normalize)
    P.subprocess, P.graph_args = Shim(case), saved[1] if direct else case.graph_args
    # Only the key that this flow's job gives its ledger calls is one word: windmill-<job>-<UTC time> (the window step makes it from the
    # engine and the id of the flow job). The fixture's own key is already <ledger-run-key> there, and a flow that sends another key,
    # of another engine or job or in another form, keeps it as written and differs from the fixture.
    P.LEDGER_KEY = re.compile(re.escape(f"windmill-{FLOW_JOB}-") + r"\d{8}T\d{6}Z")

    def normalize(value, folders, now, key=None):
        # The resume link of the flow's wait is written as the fixture's link, before a body is kept as its digest, so that a
        # digest of a body that holds the link is the fixture's digest.
        out = saved[3](value, folders, now, key)
        return RESUME_LINK.sub(FIXTURE_LINK + re.sub("[^a-z0-9]", "", name.lower())[:40], out) if isinstance(out, str) else out

    P.normalize = normalize
    try:
        out = P.run_case(name, plant, resume)
        walks = list(case.flows.values())
        out["_ran"] = [f for w in walks for f in w.ran]
        out["_runner_calls"] = sum(w.runner_calls for w in walks)
        return out
    finally:
        P.subprocess, P.graph_args, P.LEDGER_KEY, P.normalize = saved


# ---- the comparison

def unified(rows):
    """The rows with each resume link as one word. The whole body of a row (with_whole) keeps its link as the run wrote it, because a
    digest is made again from it, and the fixture's digests are of bodies that hold the link."""
    out = []
    for r in rows:
        row = json.loads(RESUME_LINK.sub("<resume-link>", json.dumps({k: v for k, v in r.items() if k != "whole"})))
        out.append({**row, "whole": r["whole"]} if "whole" in r else row)
    return out


def reduced(body, keys, digest):
    """The body of a listed row without the listed keys: the scalars of its top level when either side of the pair is a digest
    (a body over P.LIMIT is kept as its digest, and the digest has only the scalars), else the whole body."""
    kept = (body.get("scalars") or {}) if isinstance(body, dict) and "sha256" in body else body
    if digest and isinstance(kept, dict):
        kept = P.top_scalars(kept)
    return {"kept": {k: v for k, v in kept.items() if k not in keys}} if isinstance(kept, dict) else kept


def plain(value):
    """`value` with each number of a zero fraction written as an integer (1.0 as 1), and in a text only the number that FLOAT_TEXT
    names: the expressions of the flow hand a value on through JSON in JavaScript, which has one number type, so a body that held 1.0
    holds 1 when the step gets it, as in Windmill itself, and the step writes its file from that body. Both sides are read this way,
    in a row and in a file. A string that holds 1.0 anywhere else is a different string."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        return FLOAT_TEXT.sub(r"\1\2", value)
    return value


def as_float(value, keys, key=None):
    """`value` with the whole numbers under `keys` (at any depth, a list under its key too) as floats again."""
    if isinstance(value, dict):
        return {k: as_float(v, keys, k) for k, v in value.items()}
    if isinstance(value, list):
        return [as_float(v, keys, key) for v in value]
    if isinstance(value, int) and not isinstance(value, bool) and key in keys:
        return float(value)
    return value


def resume_token(body):
    """The body of the check of the wait's answer in the fixture's form, 'Bearer <token>' as authorization and the answer's body
    or null as body, from Windmill's: authorization null with the body {token} or {token, body} (GW29 of #243: an answer padded for
    its size), and no other key. The cancel object of the deadline job (CANCEL) with authorization null is the wake's null body.
    Any other pair of authorization and body is left as it is, so it differs from the fixture's."""
    if not isinstance(body, dict) or "sha256" in body or body.get("authorization") is not None:
        return body
    inner = body.get("body")
    if inner == CANCEL:
        return {**body, "body": None}
    if isinstance(inner, dict) and set(inner) in ({"token"}, {"token", "body"}) and isinstance(inner["token"], str):
        return {**body, "authorization": "Bearer " + inner["token"], "body": inner.get("body")}
    return body


SHAPES = {"check-resume-token": resume_token}


def nested_leaf(value, depth=0):
    """(the dict or list that holds a scalar at least two levels down, its key or index) for the first such leaf of `value`, or None."""
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, inner in items:
        if isinstance(inner, (dict, list)):
            found = nested_leaf(inner, depth + 1)
            if found:
                return found
        elif depth >= 2 and isinstance(inner, (str, int, float)) and not isinstance(inner, bool):
            return value, key
    return None


def is_digest(row):
    return isinstance(row.get("body"), dict) and "sha256" in row["body"]


def body_is_not_whole(row):
    """True when a row that carries its whole body (with_whole) holds a body that is not what the run kept of it: P.shrink of the whole
    body, with each resume link as one word. A row-side plant in the body of a row that a listed difference reads from its whole body
    (a FLOAT_KEYS or SHAPES entry) would otherwise pass, as n8n's float_field_problems refuses a row digest that is not the digest of its
    whole body (#276)."""
    if row.get("whole") is None:
        return False
    return row.get("body") != json.loads(RESUME_LINK.sub("<resume-link>", json.dumps(P.shrink(row["whole"]))))


def listed_pair(fixture_row, row, differences):
    """The two rows as the comparison reads them. For a listed row (P.listed_form's rule: the body without the listed keys, every
    other key nested ones too) of a PR 201 entry whose body is a digest on either side, only the top-level scalars of the digest are
    compared: the fixture keeps no more of that body, and the keys that differ are in what the digest does not show. An entry of
    WINDMILL_DIFFERENCES is not read that way: a SHAPES entry makes the token of the check one word on both sides, and a FLOAT_KEYS
    entry makes the digest of the flow's whole body again, with the floats the fixture holds, so the two digests are compared whole."""
    step = P.LEDGER_NAME if row["step"] in P.LEDGER_STEPS else row["step"]
    listed = {name: ks for name, (of_step, call, ks, _why) in differences.items() if of_step == step
              and (call is None or P.field(row.get("body"), "call") == call or P.field(fixture_row.get("body"), "call") == call)}
    keys = {k for ks in listed.values() for k in ks}
    digest = is_digest(fixture_row) or is_digest(row)
    bodies = [fixture_row.get("body"), row.get("body")]
    for name in listed:
        if name in FLOAT_KEYS and "whole" in row:
            # the digest's own scalars read the resume link as one word, as the rows do (its sha256 is of the fixture's form of the link)
            bodies[1] = json.loads(RESUME_LINK.sub("<resume-link>", json.dumps(P.shrink(as_float(row["whole"], FLOAT_KEYS[name])))))
        if name in SHAPES and is_digest(row) and "whole" in row:
            # The flow's body was kept as its digest (an answer padded for its size): its whole body in the fixture's form, as a digest.
            bodies[1] = P.shrink(SHAPES[name](row["whole"]))
        elif name in SHAPES:
            bodies = [SHAPES[name](b) for b in bodies]
    out = []
    for r, body in zip((fixture_row, row), bodies):
        body = reduced(body, keys, digest) if keys else body
        out.append(P.canon(plain([r["kind"], step, body, r["status"], r["continue"], r.get("answer")])))
    if body_is_not_whole(row):
        out[1] = P.canon(["the row's own body is not its whole body", out[1]])
    return out


def order_problems(fixture_rows, rows, differences):
    """GW19, as P.order_problems: the rows of each server in call order, the run-level calls in the fixture's order, the order across
    servers free. One line for each group that differs, at its first row that differs."""
    groups = {}
    for side, items in ((0, fixture_rows), (1, rows)):
        for row in items:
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


def exit_problems(runs, want_runs, differences=None):
    """The processes of a case in the fixture's order, each with the fixture's exit code, or with the walk's own code for a process
    of EXIT_DIFFERENCES."""
    differences = EXIT_DIFFERENCES if differences is None else differences
    got, want = [(r["process"], r["exit"]) for r in runs], [(r["process"], r["exit"]) for r in want_runs]
    if [p for p, _ in got] != [p for p, _ in want]:
        return [f"processes {[p for p, _ in got]}, the fixture's {[p for p, _ in want]}"]
    return [f"{p} exits {e}, the fixture's {w}" for (p, e), (_, w) in zip(got, want)
            if e != w and differences.get(p, (None, None))[:2] != (w, e)]


def problems_of(case, want, differences=None):
    """What differs between a case run through the flow and the fixture's case, as a list of lines."""
    differences = differences or DIFFERENCES
    fixture_rows, rows = unified(want["rows"]), flow_rows(case)
    found = ran_problems(case) + key_problems(case)
    found += order_problems(fixture_rows, rows, differences)
    found += P.run_status_problems(fixture_rows, P.with_whole(unified(case["rows"]), case))
    found += P.report_problems(case["_whole"])
    found += stop_problems(case, want)
    found += ledger_problems(case["ledger"], want["ledger"])
    found += file_problems(case["files"], want["files"])
    return found


def flow_rows(case):
    """The rows of the case as the comparison reads them, each with the whole body of the row (a FLOAT_KEYS entry needs it)."""
    return unified(P.with_whole(case["rows"], case))


def ran_problems(case):
    """The Windmill flow ran this case: its walk ran the flow's own engine_run script (the first step of the built flow), and made as
    many runner calls as the rows have steps of the runner, and the window row carries the flow job that it ran under. A case that
    run_case started another way, a graph or the interpreter, has none of these."""
    ran, calls = case.get("_ran", []), case.get("_runner_calls", 0)
    steps = sum(1 for r in case["rows"] if r["kind"] == "step")
    found = []
    if "engine_run.py" not in ran:
        found.append(f"flow did not run: its scripts were {sorted(set(ran))}")
    if calls != steps:
        found.append(f"flow did not run every step: {calls} runner calls for {steps} rows of steps")
    windows = [r["body"] for r in case["_whole"] if r["step"] == "morning-check-run-window" and r["kind"] == "step"]
    if windows and any(w.get("engine") != "windmill" or w.get("execution_id") != FLOW_JOB for w in windows):
        found.append("flow did not run: a window row is not of the flow job")
    return found


def key_problems(case):
    """Every ledger call of the run carries the one key of the flow's job (windmill-<job>-<time>, one word <ledger-run-key> in the rows,
    and only that key is rewritten to it): a call that sends another key, whatever its form, keeps it as written. A run that stops
    before start_run has no ledger call (ledger_problems compares the calls themselves)."""
    keys = {P.field(r["body"], "run_key") for r in case["_whole"] if r["kind"] == "step" and r["step"] in P.LEDGER_STEPS}
    keys.discard(None)
    return [] if not keys or keys == {"<ledger-run-key>"} else [f"ledger calls carry the run keys {sorted(map(str, keys))}, not the flow job's"]


def replace_in_exprs(node, old, new):
    """Replace `old` by `new` in the text of each expression under `node` (a flow, or a part of one), and say how many were changed."""
    count = 0
    if isinstance(node, dict):
        if isinstance(node.get("expr"), str) and old in node["expr"]:
            node["expr"] = node["expr"].replace(old, new)
            count += 1
        for v in node.values():
            count += replace_in_exprs(v, old, new)
    elif isinstance(node, list):
        for v in node:
            count += replace_in_exprs(v, old, new)
    return count


def stop_problems(case, want):
    """The stop of a finish_run (ledger-finish hides it from the row compare: PR 201 difference 2): its step, status and outcome are
    those of the fixture's last row of that step, or error and null where the step has no row (stop_record.py)."""
    found = []
    for r in case["_whole"]:
        stop = r["body"].get("stop") if P.is_finish(r) else None
        if not isinstance(stop, dict):
            continue
        rows = [w for w in want["rows"] if w["kind"] == "step" and w["step"] == P.STEP_OF.get(stop.get("step"))]
        status, outcome = "error", None
        if rows:
            status, answer = rows[-1]["status"], rows[-1].get("answer")
            output = answer.get("output") if isinstance(answer, dict) else None
            outcome = output.get("outcome") if isinstance(output, dict) and isinstance(output.get("outcome"), str) else None
            if isinstance(answer, dict) and "sha256" in answer:  # an answer kept as its digest shows no outcome
                outcome = stop.get("outcome")
        if (stop.get("status"), stop.get("outcome")) != (status, outcome):
            found.append(f"stop of finish_run: {stop}, the fixture's rows of its step give status {status} and outcome {outcome}")
    return found


def ledger_problems(got, want):
    """The ledger calls as {call, status} in call order (run_status is compared by run_status_problems: the ledger step picks it)."""
    key = lambda items: [(i["call"], i["status"]) for i in items]  # noqa: E731
    return [] if key(got) == key(want) else [f"ledger: fixture {key(want)}, flow {key(got)}"]


def file_problems(got, want):
    names = sorted(set(got) | set(want))
    return [f"file {n}: fixture {P.canon(want.get(n))[:200]}, flow {P.canon(got.get(n))[:200]}" for n in names
            if P.canon(plain(got.get(n))) != P.canon(plain(want.get(n)))]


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
        self.assertEqual(exit_problems(case["runs"], want_of(P.NIGHT)["runs"]), [])

    def test_every_difference_of_the_table_names_a_row_of_the_night(self):
        rows = self.ran(P.NIGHT)["rows"]
        stale = [n for n, (s, call, _k, _w) in WINDMILL_DIFFERENCES.items()
                 if not any((P.LEDGER_NAME if r["step"] in P.LEDGER_STEPS else r["step"]) == s
                            and (call is None or P.field(r.get("body"), "call") == call) for r in rows)]
        self.assertEqual(stale, [])

    def night(self):
        """The night's rows of the flow with their whole bodies, as copies, and the fixture's rows."""
        return [dict(r) for r in flow_rows(self.ran(P.NIGHT))], unified(want_of(P.NIGHT)["rows"])

    def test_the_order_across_servers_is_free(self):
        rows, fixture = self.night()
        across = sorted(rows, key=lambda r: (P.server_of(r) != "lab-b",))
        self.assertEqual(order_problems(fixture, across, DIFFERENCES), [])

    # ---- the plants: each rule of the comparison must fail on a defect
    def test_plant_a_row_moved_within_one_server_fails(self):
        rows, fixture = self.night()
        moved = order_problems(fixture, P.moved(rows, "lab-a"), DIFFERENCES)
        self.assertTrue(any(p.startswith("lab-a:") for p in moved), moved[:1])

    def test_plant_a_run_level_call_moved_fails(self):
        rows, fixture = self.night()
        moved = order_problems(fixture, P.moved(rows, P.RUN_LEVEL), DIFFERENCES)
        self.assertTrue(any(p.startswith(P.RUN_LEVEL + ":") for p in moved), moved[:1])

    def test_plant_a_body_field_changed_fails(self):
        rows, fixture = self.night()
        r = next(r for r in rows if r["step"] == "collection-health-gate")
        r["body"] = {**r["body"], "planted": True}
        found = order_problems(fixture, rows, DIFFERENCES)
        self.assertTrue(found, "a body with one more field compared equal")

    def test_plant_a_body_changed_in_each_row_fails(self):
        # #276: every row of the night, one at a time, with its own body changed and its whole body left as it was. Listed rows read the
        # whole body, so without the check of a row's body against its whole body 7 of the 118 rows of the night passed.
        rows, fixture = self.night()
        passed = []
        for n, r in enumerate(rows):
            body = r["body"]
            changed = {**body, "bytes": body["bytes"] + 1} if is_digest(r) else {"planted": body}
            planted_rows = [{**x, "body": changed} if i == n else x for i, x in enumerate(rows)]
            if not order_problems(fixture, planted_rows, DIFFERENCES):
                passed.append((n, r["step"]))
        self.assertEqual(passed, [], f"{len(passed)} of {len(rows)} row plants compared equal")

    def test_plant_a_ledger_call_dropped_fails(self):
        case = self.ran(P.NIGHT)
        rows = [r for r in flow_rows(case) if not (r["step"] in P.LEDGER_STEPS and P.field(r["body"], "call") == "start_run")]
        found = order_problems(unified(want_of(P.NIGHT)["rows"]), rows, DIFFERENCES)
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
        rows, fixture = self.night()
        for name in DIFFERENCES:
            fewer = {k: v for k, v in DIFFERENCES.items() if k != name}
            with self.subTest(difference=name):
                self.assertTrue(order_problems(fixture, rows, fewer), f"{name} is listed and the rows do not need it")

    def test_plant_each_key_taken_out_of_a_difference_fails(self):
        # A key that no row needs is a hole: it hides a value that nobody listed it for. Where every row of the step is kept as a
        # digest the keys are compared by the digest's scalars only, so a key of what the digest does not show is not tried.
        rows, fixture = self.night()
        for name, (step, call, keys, why) in DIFFERENCES.items():
            of_step = [r for r in fixture + rows if (P.LEDGER_NAME if r["step"] in P.LEDGER_STEPS else r["step"]) == step]
            for key in keys:
                if of_step and all(is_digest(r) for r in of_step):
                    continue
                fewer = {**DIFFERENCES, name: (step, call, tuple(k for k in keys if k != key), why)}
                with self.subTest(difference=name, key=key):
                    self.assertTrue(order_problems(fixture, rows, fewer), f"{key} is listed for {name} and the rows do not need it")

    def test_plant_each_float_key_taken_out_of_a_float_entry_fails(self):
        # The five float steps (and the check input) keep no key of their body set aside: a float key is the one thing that makes the
        # flow's body its digest again as the fixture's. A float key that the rows do not need is a hole, and one the rows need and the
        # table lacks must fail the digest of the step, a step that is kept as a digest in every row too.
        rows, fixture = self.night()
        saved = dict(FLOAT_KEYS)
        try:
            for name, keys in saved.items():
                for key in keys:
                    FLOAT_KEYS[name] = tuple(k for k in keys if k != key)
                    with self.subTest(difference=name, key=key):
                        self.assertTrue(order_problems(fixture, rows, DIFFERENCES), f"{key} is a float key of {name} and the rows do not need it")
                    FLOAT_KEYS[name] = keys
        finally:
            FLOAT_KEYS.clear()
            FLOAT_KEYS.update(saved)

    def test_plant_a_flipped_digest_or_a_nested_value_in_a_step_of_the_table_fails(self):
        # M1 of the review of #289: an entry that lists no key compares the whole body of its step. Flip the sha256 of the fixture's
        # digest, or one nested leaf of the flow's body, for the first row of each step that the table names: both must fail, whether
        # the step's bodies are kept as digests or are whole.
        rows, fixture = self.night()
        for name, (step, call, keys, why) in DIFFERENCES.items():
            if name in ("check-resume-token", "window-engine"):
                continue  # these two list a shape or keys of their own, and have their own plants
            of_step = [r for r in rows if (P.LEDGER_NAME if r["step"] in P.LEDGER_STEPS else r["step"]) == step]
            want = next(r for r in fixture if (P.LEDGER_NAME if r["step"] in P.LEDGER_STEPS else r["step"]) == step)
            self.assertEqual(keys, (), name)
            if is_digest(want):
                bent = dict(want, body=dict(want["body"], sha256="0" * 64))
                with self.subTest(difference=name, plant="sha256"):
                    self.assertTrue(order_problems([bent if r is want else r for r in fixture], rows, DIFFERENCES), f"{name}: a flipped sha256 compared equal")
            row = of_step[0]
            whole = json.loads(json.dumps(row["whole"]))
            leaf = nested_leaf(whole)
            self.assertIsNotNone(leaf, f"{name}: the body has no nested leaf to flip")
            leaf[0][leaf[1]] = "planted"
            planted_rows = [{**r, "body": P.shrink(whole), "whole": whole} if r is row else r for r in rows]
            with self.subTest(difference=name, plant="leaf"):
                self.assertTrue(order_problems(fixture, planted_rows, DIFFERENCES), f"{name}: a flipped nested value compared equal")

    def plant_run_key(self, other):
        # The flow itself sends the run key: the ledger calls get it from the window's output, and the key is changed there.
        flow = json.loads(json.dumps(FLOW))
        self.assertTrue(replace_in_exprs(flow, "results.window?.output?.ledger_run_key", other), "the plant changed nothing")
        case = case_of(P.NIGHT, self.node, flow)
        self.assertTrue(key_problems(case), "a ledger call with another run key was one word with the flow's own")

    # One test method for each other run key: each runs the whole night through a changed flow (14 s), and the five in one method were
    # a case of 70 s on an idle box. CI has no limit for one method: tools/ci_select.py cuts a whole file at FILE_TIMEOUT_SECONDS
    # (600 s), so what the split buys is a failure that names its run key (#320).
    def test_plant_a_ledger_call_with_another_run_id_fails(self):
        self.plant_run_key('"windmill-other-run-id"')

    def test_plant_a_ledger_call_with_a_colon_run_id_fails(self):
        self.plant_run_key('"windmill:other-run-id"')

    def test_plant_a_ledger_call_with_another_engine_fails(self):
        self.plant_run_key(f'"langgraph-{FLOW_JOB}-{RUN_KEY_STAMP}"')

    def test_plant_a_ledger_call_with_another_job_fails(self):
        self.plant_run_key(f'"windmill-otherjob-{RUN_KEY_STAMP}"')

    def test_plant_a_ledger_call_with_the_colon_form_fails(self):
        self.plant_run_key(f'"windmill:{FLOW_JOB}"')

    def test_plant_a_check_with_an_authorization_beside_the_token_or_another_body_key_fails(self):
        rows, fixture = self.night()
        row = next(r for r in rows if r["step"] == "approval-check-resume")
        self.assertEqual((row["body"]["authorization"], list(row["body"]["body"])), (None, ["token"]))
        for name, body in (("an authorization", {**row["body"], "authorization": "Bearer " + row["body"]["body"]["token"]}),
                           ("a body key", {**row["body"], "body": {**row["body"]["body"], "extra": 1}}),
                           ("a body beside the token that the fixture's check has not", {**row["body"], "body": {
                               **row["body"]["body"], "body": "planted"}}),
                           ("the token and its Bearer form", {**row["body"], "authorization": "Bearer <jwt>"})):
            planted = [{**r, "body": body} if r is row else r for r in rows]
            with self.subTest(plant=name):
                self.assertTrue(order_problems(fixture, planted, DIFFERENCES), f"{name} compared equal")

    def test_a_wake_and_a_padded_answer_are_the_fixture_forms_and_any_other_body_differs(self):
        # GW29 of #243, on the night's check row: the wake's check (the cancel object here, a null body in the fixture), and a check
        # body over P.LIMIT that both sides keep as a digest (the token and a padded body here, the Bearer form there).
        rows, fixture = self.night()
        row = next(r for r in rows if r["step"] == "approval-check-resume")
        want = next(r for r in fixture if r["step"] == "approval-check-resume")
        woke = {**want, "body": {**want["body"], "authorization": None, "body": None}}

        def pair(fixture_body, body, whole=None):
            # the night's row has its own whole body: a planted body is paired with the whole body given here, or with none
            flow_row = {**{k: v for k, v in row.items() if k != "whole"}, "body": body, **({"whole": whole} if whole is not None else {})}
            return len(set(listed_pair({**want, "body": fixture_body}, flow_row, DIFFERENCES))) == 1

        self.assertTrue(pair(woke["body"], {**row["body"], "body": CANCEL}), "the cancel object is not the wake's null body")
        for name, inner in (("another error object", {"error": {"name": "SuspendedTimedOut", "message": "test"}}),
                            ("the cancel object and a token", {**CANCEL, "token": "<jwt>"}), ("an empty body", {})):
            with self.subTest(plant=name):
                self.assertFalse(pair(woke["body"], {**row["body"], "body": inner}), f"{name} compared equal to the wake")
        padded = {**row["body"], "body": {**row["body"]["body"], "body": "x" * 30000}}
        fixture_padded = P.shrink({**want["body"], "body": "x" * 30000})
        self.assertIn("sha256", fixture_padded)
        self.assertTrue(pair(fixture_padded, P.shrink(padded), padded), "the padded answer differs from the fixture's form")
        for name, whole in (("another padding", {**padded, "body": {**padded["body"], "body": "y" * 30000}}),
                            ("an authorization beside the token", {**padded, "authorization": "Bearer <jwt>"})):
            with self.subTest(plant=name):
                self.assertFalse(pair(fixture_padded, P.shrink(whole), whole), f"{name} compared equal")

    def refused_check_problems(self, case):
        """GW28 of #243 in a size case: decide gets the output of the check of resume-refused, the first check of the wait."""
        steps = [r for r in case["_whole"] if r["kind"] == "step"]
        checks = [r["answer"] for r in steps if r["step"] == "approval-check-resume"]
        decides = [r["body"] for r in steps if r["step"] == "morning-check-approval-decide"]
        if not checks or len(decides) != 1:
            return [f"{len(checks)} checks and {len(decides)} decide calls"]
        got = decides[0].get("resume_check")
        return [] if got == checks[0] else [f"decide gets {json.dumps(got)[:300]}, not the first check {json.dumps(checks[0])[:300]}"]

    def test_plant_each_exit_difference_taken_out_and_any_other_exit_fails(self):
        for label in EXIT_DIFFERENCES:
            name = next(n for n, _p, _r in P.plan() if label in [r["process"] for r in want_of(n)["runs"]])
            runs = self.ran(name)["runs"]
            with self.subTest(process=label):
                self.assertEqual(exit_problems(runs, want_of(name)["runs"]), [])
                fewer = {k: v for k, v in EXIT_DIFFERENCES.items() if k != label}
                self.assertTrue(exit_problems(runs, want_of(name)["runs"], fewer), f"{label} is listed and the case does not need it")
        runs = self.ran(P.NIGHT)["runs"]
        self.assertTrue(exit_problems([{**r, "exit": 1} if r["process"] == "run" else r for r in runs], want_of(P.NIGHT)["runs"]))
        self.assertTrue(exit_problems(runs[:-1], want_of(P.NIGHT)["runs"]))

    def test_the_size_cases_give_decide_the_check_of_the_refused_answer(self):
        for name in SIZE_CASES:
            with self.subTest(case=name):
                self.assertEqual(self.refused_check_problems(self.ran(name)), [])

    def test_plant_decide_that_takes_the_round_of_an_answer_refused_for_its_size_fails_the_size_cases(self):
        old = planted(FLOW_DIR / "decide_input.py", (' and r.get("checked") is True', ""))
        for name in SIZE_CASES:
            with self.subTest(case=name):
                case = case_of(name, self.node, scripts={"decide_input.py": old})
                self.assertTrue(self.refused_check_problems(case), f"{name}: the old rule of decide gave the refused check")
                self.assertTrue(problems_of(case, want_of(name)), f"{name}: the old rule of decide compared equal to the fixture")

    def test_plant_a_nested_key_in_a_body_kept_as_a_digest_fails(self):
        rows, fixture = self.night()
        row = next(r for r in rows if r["step"] == "morning-check-check-input")
        whole = json.loads(json.dumps(row["whole"]))
        inner = next(v for v in whole.values() if isinstance(v, dict))
        inner["planted"] = True
        self.assertEqual(P.top_scalars(whole), P.top_scalars(row["whole"]), "the plant changed a scalar of the top level")
        planted = [{**r, "body": P.shrink(whole), "whole": whole} if r is row else r for r in rows]
        self.assertTrue(order_problems(fixture, planted, DIFFERENCES), "a nested key in a digested body compared equal")

    def test_plant_a_string_with_a_whole_number_fraction_fails(self):
        rows, fixture = self.night()
        pick = lambda items: next(r for r in items if r["step"] == "collection-health-gate")  # noqa: E731
        want_row, row = pick(fixture), pick(rows)
        planted_want = [{**r, "body": {**r["body"], "note": "build 2"}} if r is want_row else r for r in fixture]
        planted = [{**r, "body": {**r["body"], "note": "build 2.0"}} if r is row else r for r in rows]
        self.assertTrue(order_problems(planted_want, planted, DIFFERENCES), "build 2 and build 2.0 compared equal")
        self.assertTrue(file_problems({"a.txt": "build 2.0"}, {"a.txt": "build 2"}), "a file text with 2.0 against 2 compared equal")
        # what is allowed: a number as 1 for 1.0 in a row and in a file, and the line that FLOAT_TEXT names
        self.assertEqual(file_problems({"a.json": {"n": [1, {"m": 2}]}}, {"a.json": {"n": [1.0, {"m": 2.0}]}}), [])
        self.assertEqual(file_problems({"a.md": "duration_vs_original 1"}, {"a.md": "duration_vs_original 1.0"}), [])
        self.assertTrue(file_problems({"a.md": "duration_vs_original 11"}, {"a.md": "duration_vs_original 11.05"}))

    def test_plant_a_case_that_did_not_run_through_the_flow_fails(self):
        # run_case starts the graph (the interpreter here) as for the fixture, with no walk of the flow behind it.
        case = case_of(P.NIGHT, self.node, direct=True)
        found = problems_of(case, want_of(P.NIGHT))
        self.assertTrue(any(p.startswith("flow did not run") for p in found), found[:2])

    def test_plant_a_finish_with_another_stop_fails(self):
        for name in (n for n, _p, _r in P.plan() if n.startswith("stop-")):
            case = self.ran(name)
            at = next((n for n, r in enumerate(case["_whole"]) if P.is_finish(r) and isinstance(r["body"].get("stop"), dict)), None)
            if at is not None:
                break
        else:
            self.fail("no stop case has a finish_run with a stop")
        row = case["_whole"][at]
        stop = {**row["body"]["stop"], "outcome": "planted-outcome"}
        whole = [{**r, "body": {**r["body"], "stop": stop}} if n == at else r for n, r in enumerate(case["_whole"])]
        self.assertEqual(stop_problems(case, want_of(name)), [])
        self.assertTrue(stop_problems({**case, "_whole": whole}, want_of(name)), "a finish_run with another stop compared equal")


def add_case(name):
    def test(self):
        case = self.ran(name)
        want = want_of(name)
        self.assertEqual(problems_of(case, want), [])
        self.assertEqual(exit_problems(case["runs"], want["runs"]), [])
    setattr(RowCases, "test_case_" + re.sub("[^a-z0-9]", "_", name.lower()), test)


for _name, _plant, _resume in P.plan():
    if _name != P.NIGHT:
        add_case(_name)

if __name__ == "__main__":
    unittest.main()
