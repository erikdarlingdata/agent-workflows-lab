"""The generated n8n export against the morning-check parity rows (#148 part 7b).

    python engines/n8n/tests/test_generated_parity.py

engines/n8n/workflows/morning-check.generated.json (generate.py on workflows/morning-check.json) is run offline by n8n_offline.py,
with the real steps behind the recording proxy and the recorded night `lab-night-1` of engines/lite-replay, for every case of
workflows/tests/morning-check.parity.json: the night, a wait of two rounds, a wait that ran out, and one planted stop for each id.
The cases, the setup of a case (the runner, the proxy, the replay of Lite, the planted stop, the signed and the refused answer, the
wait that runs out), normalize and the comparison are those of engines/langgraph/tests/test_workflow_parity.py, imported, not
copied. The run of one case is that file's run_case with its two processes (the run and the resume) played by this export in place of
the hand graph: the shim below answers each one. n8n_offline has no Wait node, so PausableRun holds the run at "Wait for approval"
and resumes it with the item that n8n would give (the signed answer of the approver, or the items that went in when the wait ran out).

The comparison is GW19: the rows of each server in call order, the run-level calls (ledger calls, server list, findings build, report) in
the fixture's order, the order across servers free; the files that the real steps wrote and the ledger calls as the LangGraph point
compares them. A row that differs by one of the differences of N8N_DIFFERENCES is compared without the listed keys, and each listed
difference must be used by a row of some case. Two more are named in the code: GW27 (a wait that refuses a late call: in the case
of a wait that ran out, the check row of the late answer and decide's resume_check, nothing else) and the whole-valued float of
fixes.md (JS writes 1.0 as 1). A row that is whole in the fixture and a digest in the export (its body is bigger in the file's form)
is read on the whole body of both.
"""
import concurrent.futures
import copy
import datetime
import hashlib
import json
import re
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "langgraph" / "tests"))
import generate  # noqa: E402
import n8n_offline  # noqa: E402
import test_workflow_parity as twp  # noqa: E402

t = twp.t
DOC = json.loads(twp.WORKFLOW_FILE.read_bytes().decode("utf-8"))
FIXTURE = json.loads(twp.FIXTURE.read_text(encoding="utf-8"))
MARKER = "n8n-offline"
START = "Run by webhook"

# The row bodies of the export that differ from the fixture because of an n8n detail, by name, in the shape of
# twp.INTERPRETER_DIFFERENCES: (step, ledger call or None, the body keys left out of both sides, the reason). The export is made from
# the same file as the interpreter's run, so PR 201's differences hold here too.
N8N_DIFFERENCES = {
    **twp.INTERPRETER_DIFFERENCES,
    "check-input-numbers": ("morning-check-check-input", None, (),
                            "JS writes a whole number that python wrote as 3.0 as 3, so the body of the export is 2 bytes shorter than "
                            "the hand graph's and its digest differs: its answer is compared as it is, and its body by check_input_problems "
                            "(the digest has no scalars to compare, so the export's whole body is read)"),
    "window-trigger": ("morning-check-run-window", None, ("trigger", "engine"),
                       "the run is by webhook, so trigger is webhook as the hand graph defaults it, and the body names the engine "
                       "(n8n here, langgraph in the fixture)"),
}


# Cases that still differ, with what is open (the handoff of part 7b): they are run and their differences are kept by
# test_the_open_cases_still_differ, which fails the day one of them matches, so that it leaves this table.
OPEN = {}


# ---------------------------------------------------------------- the export, run one process at a time

class PausableRun(n8n_offline.Run):
    """n8n_offline.Run that stops at a Wait node and goes on from it with the item that resumed it."""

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


def runner_step(port, key):
    def step(name, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/steps/{name}", json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "X-Step-Runner-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            data = e.read()  # Never Error: the body of a 504 is the answer
        try:
            answer = json.loads(data)
        except ValueError:
            return None
        return answer if isinstance(answer, dict) else None
    return step


def lite_tool(url):
    def lite(tool, arguments):
        arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        req = urllib.request.Request(url, json.dumps(request).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                                              "Authorization": "Bearer " + t.NIGHT_TOKEN})
        with urllib.request.urlopen(req, timeout=300) as resp:
            answer = json.loads(resp.read())
        texts = [b.get("text") for b in (answer.get("result") or {}).get("content") or [] if isinstance(b, dict)]
        return texts[0] if texts else json.dumps({"status": "error", "message": str(answer.get("error"))})
    return lite


def wall_clock():
    """`$now` of the run, as the hand graph reads its own: the clock of the box (the night ends in the past of it)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


RUNS = {}  # thread -> PausableRun
EXPORT = generate.generate(DOC)


class Done:
    def __init__(self, code=0):
        self.returncode, self.stdout, self.stderr = code, "{}", ""


def play(args, ran_out):
    """One process of run_case, played by the export: args are (command, thread, folder, runner port, lite url, *extra)."""
    command, thread, folder, port, lite_url, *extra = args
    key = (Path(folder) / "key").read_text().strip()
    if command == "run":
        request = json.loads(Path(extra[extra.index("--request") + 1]).read_text(encoding="utf-8"))
        run = RUNS[thread] = PausableRun(EXPORT, runner_step(port, key), lite_tool(lite_url), thread, clock=wall_clock,
                                       resume_url=f"http://127.0.0.1:5678/langgraph/morning-check/resume/{thread}")
        run.start(START, [{"body": request}])
        return Done()
    run = RUNS.get(thread)
    approval = json.loads(Path(extra[extra.index("--approval") + 1]).read_text(encoding="utf-8"))
    item = {"headers": {"authorization": approval["authorization"]}, "body": None}
    return Done(0 if run is not None and run.resume(ran_out, item) else 1)


class Shim:
    """The `subprocess` that run_case sees: the two processes of the graph go to play(), everything else to the real module."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    @staticmethod
    def run(argv, *args, **kwargs):
        if len(argv) > 1 and argv[1] == MARKER:
            return play(argv[2:], False)
        if len(argv) > 1 and argv[1].endswith("ran_out.py"):
            return play(argv[3:], True)
        return subprocess.run(argv, *args, **kwargs)


def graph_args(d, proxy_port, lite_url, command, thread, *extra, interpreted=False):
    return [sys.executable, MARKER, command, thread, str(d), str(proxy_port), lite_url, *extra]


# The export's own run key is `n8n-<execution id>-<stamp>` (run_window.py builds it from the engine, the execution id and the stamp), so
# only that form is rewritten to the fixture's word: the fixture is stored already rewritten, and a key of another engine in the export
# (the engine sent as langgraph) must stay as it is and differ.
NORMAL_KEY = re.compile(r"\bn8n-[A-Za-z0-9]{1,40}-\d{8}T\d{6}Z")
LOCK = threading.Lock()
CASES = {}


def run_cases():
    """Every case of twp.plan(), run through the export once for the process (a dict of case name -> case)."""
    with LOCK:
        if CASES:
            return CASES
        saved = (twp.subprocess, twp.graph_args, twp.LEDGER_KEY)
        twp.subprocess, twp.graph_args, twp.LEDGER_KEY = Shim(), graph_args, NORMAL_KEY
        try:
            with concurrent.futures.ThreadPoolExecutor(twp.WORKERS) as pool:
                for case in pool.map(lambda c: twp.run_case(*c), twp.plan()):
                    CASES[case["case"]] = case
        finally:
            twp.subprocess, twp.graph_args, twp.LEDGER_KEY = saved
            for run in RUNS.values():
                run.close()
        return CASES


# ---------------------------------------------------------------- the comparison

def fixture_case(name):
    return next(c for c in FIXTURE["cases"] if c["case"] == name)


def whole_numbers(value):
    """JS writes 3.0 as 3 (JSON.stringify has one form for a number): a float with a whole value as the int, in a body or an answer."""
    if isinstance(value, dict):
        return {k: whole_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [whole_numbers(v) for v in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def number_form(rows):
    """The rows with the numbers of every body and answer that is not a digest in the form of JS (a digest's own sha cannot be read)."""
    def plain(value):
        return value if isinstance(value, dict) and "sha256" in value else whole_numbers(value)
    return [{**r, "body": plain(r.get("body")), "answer": plain(r.get("answer")), **({"whole": whole_numbers(r["whole"])} if "whole" in r else {})}
            for r in rows]


def row_key(row, seen):
    """A row's place among the rows of its server and step (the n-th row of that step), the same on the fixture's side and the export's."""
    step = twp.LEDGER_NAME if row["step"] in twp.LEDGER_STEPS else row["step"]
    key = (twp.server_of(row), step)
    seen[key] = seen.get(key, 0) + 1
    return key + (seen[key],)


def is_digest(body):
    return isinstance(body, dict) and "sha256" in body


def aligned(want_rows, got):
    """The export's rows, each with its whole body (`whole`, which a listed difference reads) where the fixture's row is not a digest.
    A body over twp.LIMIT bytes is kept as its digest, and the export's file-form bodies are larger than the hand graph's, so a row can
    be whole in the fixture and a digest in the export: its listed difference is then read on the whole body of both, not on the
    scalars of one side against all the keys of the other (the to_gate row of stop-log, the write row of the night)."""
    seen = {}
    fixture = {row_key(r, seen): r for r in want_rows}
    seen, rows = {}, []
    for row in twp.with_whole(got["rows"], got):
        want = fixture.get(row_key(row, seen))
        if want is not None and is_digest(want.get("body")):
            row = {k: v for k, v in row.items() if k != "whole"}
        rows.append(row)
    return rows


# GW27: an engine whose wait refuses a call to its resume link after its limit never runs the check of a late answer. n8n's Wait step
# is one (engines/langgraph/tests/test_wait.py names this n8n form), so in the cases that wait for a late answer the export has no
# approval-check-resume row for it and decide gets resume_check null. LangGraph (and Windmill, if its deadline loop runs the check)
# runs the check and has no such difference.
WAIT_REFUSES_LATE_CALL = ("wait-ran-out",)
CHECK_STEP, DECIDE_STEP = twp.STEP_OF["check"], twp.STEP_OF["decide"]


def without_late_check(want_rows, got, got_rows):
    """The rows of a case of WAIT_REFUSES_LATE_CALL with exactly what GW27 names set aside: the fixture's check row of the late answer
    is dropped, and the export's decide body is replaced by the fixture's when it is the fixture's own body with resume_check null
    (the export's whole body with the check's answer put in resume_check has the fixture's digest). Anything else is left as it is,
    so that it shows as a difference: a second check row, a resume_check that is not null, a decide field that differs, a row missing."""
    checks = [n for n, r in enumerate(want_rows) if r["step"] == CHECK_STEP]
    decides = [n for n, r in enumerate(got_rows) if r["step"] == DECIDE_STEP]
    fixture_decide = [r for r in want_rows if r["step"] == DECIDE_STEP]
    if len(checks) != 1 or len(decides) != 1 or len(fixture_decide) != 1 or any(r["step"] == CHECK_STEP for r in got_rows):
        return want_rows, got_rows
    whole = got["_whole"][decides[0]]["body"]
    if not isinstance(whole, dict) or whole.get("resume_check", "absent") is not None or canon_shrunk(whole) != twp.canon(got_rows[decides[0]]["body"]):
        return want_rows, got_rows
    check = want_rows[checks[0]]
    if twp.canon(twp.shrink({**whole, "resume_check": check.get("answer")})) != twp.canon(fixture_decide[0]["body"]):
        return want_rows, got_rows
    rows = list(got_rows)
    rows[decides[0]] = {k: v for k, v in rows[decides[0]].items() if k != "whole"} | {"body": fixture_decide[0]["body"]}
    return [r for n, r in enumerate(want_rows) if n != checks[0]], rows


def canon_shrunk(body):
    return twp.canon(twp.shrink(body))


# fixes.md: JS writes a whole-valued float as an int (the body that the real write step gets from the export has 1 where the hand
# graph's has 1.0), so the text of the step differs by that number alone. A token that is digits, ".0", not preceded by a digit or a dot and not
# followed by a digit or by a dot and a digit (a version such as 3.0.1) is read as the int, on both sides, and a dot that ends a sentence may
# follow; any other change of a number (1.5, 2) still differs.
WHOLE_FLOAT = re.compile(r"(?<![\d.])(\d+)\.0(?!\d|\.\d)")


def file_form(name, value):
    if name.endswith(".fixes.md") and isinstance(value, list):
        return [WHOLE_FLOAT.sub(r"\1", line) if isinstance(line, str) else line for line in value]
    return value


def whole_leaf_paths(value, path=()):
    """The paths of the whole-number leaves (ints, not flags) of a body."""
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in whole_leaf_paths(v, path + (k,))]
    if isinstance(value, list):
        return [p for n, v in enumerate(value) for p in whole_leaf_paths(v, path + (n,))]
    return [path] if isinstance(value, int) and not isinstance(value, bool) else []


def float_at(value, path):
    """A copy of `value` with the leaf at `path` read back as a float (3 as 3.0)."""
    value = copy.deepcopy(value)
    node = value
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = float(node[path[-1]])
    return value


def check_input_problems(want_rows, got):
    """The body of the check-input row, which is a digest in the fixture with no scalars to compare (its listed difference leaves the
    scalars out). The export's whole body is read instead: it must give the fixture's sha256 when one of its whole-number leaves is
    read back as a float (python wrote 3.0 where JS wrote 3), so a nested value that changed, a key added or one dropped is a difference."""
    step = N8N_DIFFERENCES["check-input-numbers"][0]
    seen, fixture = {}, {}
    for r in want_rows:
        fixture[row_key(r, seen)] = r
    seen, problems = {}, []
    for row in twp.with_whole(got["rows"], got):
        key = row_key(row, seen)
        want, whole = fixture.get(key), row.get("whole")
        if row["step"] != step or want is None or not is_digest(want.get("body")) or whole is None:
            continue
        sha = want["body"]["sha256"]
        if not any(hashlib.sha256(twp.canon(float_at(whole, p)).encode("ascii")).hexdigest() == sha
                   for p in whole_leaf_paths(whole)):
            problems.append(f"{key[0]}: {step} body (row {key[2]}) is not the fixture's body with one whole number read as a float")
    return problems


def case_problems(want, got, differences=None, wait_refuses=None):
    """What differs between a fixture case and a run of the export (GW19 for the rows, the night's own compare for files and ledger).
    `wait_refuses` is the tuple of case names that GW27's difference applies to (WAIT_REFUSES_LATE_CALL by default)."""
    differences = N8N_DIFFERENCES if differences is None else differences
    wait_refuses = WAIT_REFUSES_LATE_CALL if wait_refuses is None else wait_refuses
    want_rows, got_rows = want["rows"], aligned(want["rows"], got)
    if want["case"] in wait_refuses:
        want_rows, got_rows = without_late_check(want_rows, got, got_rows)
    problems = twp.order_problems(number_form(want_rows), number_form(got_rows), differences)
    problems += check_input_problems(want["rows"], got)
    problems += twp.run_status_problems(want["rows"], twp.with_whole(got["rows"], got))
    problems += twp.report_problems(got["_whole"])
    # the ledger calls and their answers; the run_status of a finish_run is compared above, by what the ledger step picks from the body
    calls = lambda case: [(c["call"], c["status"]) for c in case["ledger"]]  # noqa: E731
    if calls(want) != calls(got):
        problems.append(f"ledger: fixture {calls(want)}, export {calls(got)}")
    for name in sorted(set(want["files"]) | set(got["files"])):
        if file_form(name, want["files"].get(name)) != file_form(name, got["files"].get(name)):
            problems.append(f"file {name}: fixture {twp.canon(want['files'].get(name))[:200]}, export {twp.canon(got['files'].get(name))[:200]}")
    return problems


class GeneratedParity(unittest.TestCase):
    def test_every_case_of_the_rows_runs_through_the_export_and_matches(self):
        cases = run_cases()
        self.assertEqual(sorted(cases), sorted(c["case"] for c in FIXTURE["cases"]))
        for name, got in sorted(cases.items()):
            if name in OPEN:
                continue
            with self.subTest(case=name):
                problems = case_problems(fixture_case(name), got)
                self.assertEqual([p[:300] for p in problems], [])

    def test_the_export_that_is_run_reads_the_resume_link_that_n8n_gives(self):
        # the run above hands the export the fixture's own link, so a link built by hand from the execution id gives the same rows
        # there: the export is read for it here, by the rule of test_generate.py (which has its plant)
        import test_generate  # noqa: E402
        self.assertEqual(test_generate.resume_link_problems(EXPORT, DOC), [])

    def test_the_open_cases_still_differ(self):
        cases = run_cases()
        self.assertEqual([n for n in OPEN if not case_problems(fixture_case(n), cases[n])], [])

    def test_the_fixture_against_itself_finds_nothing(self):
        for case in FIXTURE["cases"]:
            self.assertEqual(twp.order_problems(case["rows"], case["rows"], N8N_DIFFERENCES), [], case["case"])

    def test_each_listed_difference_names_a_row_of_a_case_of_the_export(self):
        rows = [r for c in run_cases().values() for r in c["rows"]]
        added = {n: d for n, d in N8N_DIFFERENCES.items() if d != twp.INTERPRETER_DIFFERENCES.get(n)}
        stale = [n for n, (step, call, _keys, _why) in added.items()
                 if not any((twp.LEDGER_NAME if r["step"] in twp.LEDGER_STEPS else r["step"]) == step
                            and (call is None or twp.field(r.get("body"), "call") == call) for r in rows)]
        self.assertEqual(stale, [])

    def test_the_order_across_servers_is_free(self):
        got = run_cases()[twp.NIGHT]
        across = sorted(got["rows"], key=lambda r: (twp.server_of(r) != "lab-b",))
        want = fixture_case(twp.NIGHT)["rows"]
        self.assertEqual(twp.order_problems(want, across, N8N_DIFFERENCES), twp.order_problems(want, got["rows"], N8N_DIFFERENCES))


# Differences of PR 201 whose row of the night is a digest on both sides with the same scalars, so taking the difference out of the
# table changes nothing that a plant can see (the keys it lists are inside the digest).
SCALARS_EITHER_WAY = {"fixes-records"}


class Plants(unittest.TestCase):
    """One plant for each rule of the comparison, each on a copy of the night's run: it must fail the case."""

    def night(self):
        got = run_cases()[twp.NIGHT]
        self.base = case_problems(fixture_case(twp.NIGHT), got)  # what the night differs by now (OPEN): a plant must add to it
        return fixture_case(twp.NIGHT), copy.deepcopy(got)

    def added(self, want, got, differences=None):
        return [p for p in case_problems(want, got, differences) if p not in self.base]

    def test_a_row_moved_within_one_server_fails(self):
        want, got = self.night()
        got["rows"] = twp.moved(got["rows"], "lab-a")
        self.assertTrue([p for p in self.added(want, got) if p.startswith("lab-a:")])

    def test_a_run_level_call_moved_fails(self):
        want, got = self.night()
        got["rows"] = twp.moved(got["rows"], twp.RUN_LEVEL)
        self.assertTrue([p for p in self.added(want, got) if p.startswith(twp.RUN_LEVEL + ":")])

    def test_a_body_field_changed_fails(self):
        want, got = self.night()
        row = next(r for r in got["rows"] if r["kind"] == "tool" and r["step"] == "get_deadlocks")
        row["body"] = {**row["body"], "hours_back": 99}
        self.assertTrue([p for p in self.added(want, got) if p.startswith("lab-")])

    def test_a_ledger_call_dropped_fails(self):
        want, got = self.night()
        got["ledger"] = [c for c in got["ledger"] if c["call"] != "start_run"]
        got["rows"] = [r for r in got["rows"] if not (r["step"] in twp.LEDGER_STEPS and twp.field(r["body"], "call") == "start_run")]
        problems = self.added(want, got)
        self.assertTrue([p for p in problems if p.startswith("ledger:")])
        self.assertTrue([p for p in problems if p.startswith(twp.RUN_LEVEL + ":")])

    def test_a_file_changed_fails(self):
        want, got = self.night()
        name = sorted(got["files"])[0]
        got["files"][name] = {"planted": True}
        self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    # -- GW27: what the named difference of a wait that refuses a late call lets through, and nothing else

    def ran_out(self):
        return fixture_case("wait-ran-out"), copy.deepcopy(run_cases()["wait-ran-out"])

    @staticmethod
    def replant(got, step, change):
        """`change` applied to the whole body of the first row of `step`, and the row's body kept as shrink makes it."""
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == step)
        got["_whole"][i]["body"] = change(copy.deepcopy(got["_whole"][i]["body"]))
        got["rows"][i]["body"] = twp.shrink(got["_whole"][i]["body"])

    def test_the_ran_out_case_matches_only_with_the_late_check_set_aside(self):
        want, got = self.ran_out()
        self.assertEqual(case_problems(want, got), [])
        self.assertTrue(case_problems(want, got, wait_refuses=()), "the late check row and the decide body differ without GW27's difference")

    def test_a_decide_field_other_than_resume_check_changed_fails_in_the_ran_out_case(self):
        for field_name, value in (("wait_ran_out", False), ("authorization", "Bearer x"), ("requests", [])):
            want, got = self.ran_out()
            self.replant(got, DECIDE_STEP, lambda body: {**body, field_name: value})
            with self.subTest(field=field_name):
                self.assertTrue(case_problems(want, got))

    def test_a_resume_check_that_is_not_null_fails_in_the_ran_out_case(self):
        want, got = self.ran_out()
        self.replant(got, DECIDE_STEP, lambda body: {**body, "resume_check": {"continue": True}})
        self.assertTrue(case_problems(want, got))

    def test_a_dropped_row_that_is_not_the_late_check_fails_in_the_ran_out_case(self):
        want, got = self.ran_out()
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == "morning-check-build-findings")
        del got["rows"][i], got["_whole"][i]
        self.assertTrue(case_problems(want, got))

    def test_a_late_check_the_export_ran_is_not_excused(self):
        # an export that does run the check is compared whole, as an engine whose wait can take the late call is: a check row out of place shows
        want, got = self.ran_out()
        check = next(r for r in want["rows"] if r["step"] == CHECK_STEP)
        got["rows"].insert(0, copy.deepcopy(check))
        got["_whole"].insert(0, copy.deepcopy(check))
        self.assertTrue(case_problems(want, got))

    def test_the_late_check_may_be_missing_in_the_ran_out_case_alone(self):
        want, got = self.night()
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == CHECK_STEP)
        del got["rows"][i], got["_whole"][i]
        self.assertTrue(self.added(want, got))

    # -- the whole-valued float of fixes.md

    def test_a_whole_valued_float_of_fixes_md_is_read_as_the_int_and_nothing_else_of_a_number(self):
        self.assertEqual(file_form("a.fixes.md", ["x 1.0, y 21.0.", "z 1.5", "w 1.05", "v 3.10", "u 0.50", "s 10.01", "t 1", "r 3.0.1", "q 1.0.0"]),
                         ["x 1, y 21.", "z 1.5", "w 1.05", "v 3.10", "u 0.50", "s 10.01", "t 1", "r 3.0.1", "q 1.0.0"])
        self.assertEqual(file_form("a.json", ["x 1.0"]), ["x 1.0"])

    def test_a_number_of_fixes_md_changed_to_another_number_fails(self):
        for other in ("1.5", "2"):
            want, got = self.night()
            name = next(n for n in got["files"] if n.endswith(".fixes.md"))
            lines = got["files"][name]
            self.assertTrue(any("duration_vs_original 1," in line for line in lines))
            got["files"][name] = [line.replace("duration_vs_original 1,", f"duration_vs_original {other},", 1) for line in lines]
            with self.subTest(other=other):
                self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    def test_a_dotted_version_of_fixes_md_is_not_joined_with_another_number(self):
        # 3.0.1 is a version, not the float 3.0 and a dot: the rule must not read it as 3.1
        want, got = self.night()
        want = copy.deepcopy(want)  # night() gives the fixture's own case
        name = next(n for n in got["files"] if n.endswith(".fixes.md"))
        want["files"][name] = [want["files"][name][0] + " 3.1"] + want["files"][name][1:]
        got["files"][name] = [got["files"][name][0] + " 3.0.1"] + got["files"][name][1:]
        self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    # -- the run key of the export is the n8n form (a key of the other engine is not rewritten)

    def test_a_run_key_of_another_engine_in_the_export_is_not_rewritten_to_the_ledger_key(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        keys = {"langgraph-abc123-20260101T000000Z": "langgraph-abc123-20260101T000000Z",
                "n8n-abc123-20260101T000000Z": "<ledger-run-key>", "xn8n-abc123-20260101T000000Z": "xn8n-abc123-20260101T000000Z",
                "n8n-offline": "n8n-offline"}
        saved = twp.LEDGER_KEY
        twp.LEDGER_KEY = NORMAL_KEY
        try:
            got = twp.normalize({"run_key": list(keys)}, [], now)["run_key"]
        finally:
            twp.LEDGER_KEY = saved
        self.assertEqual(got, list(keys.values()))

    # -- the check-input body: its digest has no scalars, so the whole body is read

    @staticmethod
    def first_string_changed(value):
        """`value` with its first string leaf changed (a nested value of the body), and whether one was found."""
        if isinstance(value, str):
            return value + "x", True
        items = list(value.items()) if isinstance(value, dict) else list(enumerate(value)) if isinstance(value, list) else []
        out = copy.deepcopy(value)
        for key, item in items:
            changed, found = Plants.first_string_changed(item)
            if found:
                out[key] = changed
                return out, True
        return out, False

    def test_a_check_input_body_that_changed_fails(self):
        for what, change in (("a nested value", lambda body: self.first_string_changed(body)[0]),
                             ("an added key", lambda body: {**body, "planted": 1})):
            want, got = self.night()
            self.replant(got, "morning-check-check-input", change)
            with self.subTest(what=what):
                self.assertTrue([p for p in self.added(want, got) if "check-input" in p])

    def test_a_listed_difference_taken_out_of_the_table_fails(self):
        want, got = self.night()
        ran = {twp.LEDGER_NAME if r["step"] in twp.LEDGER_STEPS else r["step"] for r in got["rows"]}
        for name in N8N_DIFFERENCES:
            if N8N_DIFFERENCES[name][0] not in ran or name in SCALARS_EITHER_WAY:
                continue
            fewer = {k: v for k, v in N8N_DIFFERENCES.items() if k != name}
            with self.subTest(difference=name):
                self.assertTrue(self.added(want, got, fewer))


if __name__ == "__main__":
    unittest.main()
