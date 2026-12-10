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
difference must be used by a row of some case.
"""
import concurrent.futures
import copy
import datetime
import json
import os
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
                            "the hand graph's and its digest differs: the row is compared by the scalars of its body and its answer"),
    "window-trigger": ("morning-check-run-window", None, ("trigger", "engine"),
                       "the run is by webhook, so trigger is webhook as the hand graph defaults it, and the body names the engine "
                       "(n8n here, langgraph in the fixture)"),
}


# Cases that still differ, with what is open (the handoff of part 7b): they are run and their differences are kept by
# test_the_open_cases_still_differ, which fails the day one of them matches, so that it leaves this table.
OPEN = {
    "lab-night-1": "the decide body of a signed answer has no resume_check and wait_ran_out (the hand graph sends both), and fixes.md differs",
    "wait-two-rounds": "the same decide body and fixes.md as the night",
    "wait-ran-out": "n8n runs no approval-check-resume when the wait ran out, and the hand graph checks the late answer (the fixture has the row)",
    "stop-decide": "the decide body, as the night",
    "stop-fix_test": "the decide body, as the night",
    "stop-fixes": "the decide body, as the night",
    "stop-log": "lab-a's to_gate row: the stop of a collection log read gives another to_gate answer (open)",
}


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


NORMAL_KEY = re.compile(r"(?:langgraph|n8n)-[\w-]+")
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
    return [{**r, "body": plain(r.get("body")), "answer": plain(r.get("answer"))} for r in rows]


def case_problems(want, got, differences=None):
    """What differs between a fixture case and a run of the export (GW19 for the rows, the night's own compare for files and ledger)."""
    differences = N8N_DIFFERENCES if differences is None else differences
    problems = twp.order_problems(number_form(want["rows"]), number_form(got["rows"]), differences)
    problems += twp.run_status_problems(want["rows"], twp.with_whole(got["rows"], got))
    problems += twp.report_problems(got["_whole"])
    # the ledger calls and their answers; the run_status of a finish_run is compared above, by what the ledger step picks from the body
    calls = lambda case: [(c["call"], c["status"]) for c in case["ledger"]]  # noqa: E731
    if calls(want) != calls(got):
        problems.append(f"ledger: fixture {calls(want)}, export {calls(got)}")
    for name in sorted(set(want["files"]) | set(got["files"])):
        if want["files"].get(name) != got["files"].get(name):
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
                if os.environ.get("LAB_OUT"):
                    seen = [f"{r['kind'][0]}:{r['step']}:{r['status']}" for r in got["rows"] if twp.server_of(r) == twp.RUN_LEVEL]
                    want = [f"{r['kind'][0]}:{r['step']}:{r['status']}" for r in fixture_case(name)["rows"] if twp.server_of(r) == twp.RUN_LEVEL]
                    Path(os.environ["LAB_OUT"], f"parity-{name}.txt").write_text(
                        "\n".join(p[:1500] for p in problems) + "\nEXPORT RUN " + " ".join(seen) + "\nFIXTURE RUN " + " ".join(want), encoding="utf-8")
                    for label, rows in (("export", got["_whole"]), ("fixture", fixture_case(name)["rows"])) if name == twp.NIGHT else ():
                        for step in ("query-variants-check", "morning-check-build-approvals"):
                            for r in rows:
                                if r["step"] == step:
                                    Path(os.environ["LAB_OUT"], f"row-{name}-{step}-{label}.json").write_text(
                                        json.dumps({"body": r["body"], "answer": r.get("answer")}, sort_keys=True, indent=1), encoding="utf-8")
                                    break
                self.assertEqual([p[:300] for p in problems], [])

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
