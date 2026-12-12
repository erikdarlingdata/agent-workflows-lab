"""The rules of engines/langgraph/interpreter.py, on small workflow documents with stand-in steps (no runner, no Lite):
`python engines/langgraph/tests/test_interpreter.py`.

Each point builds the graph with interpreter.build_from, runs it on an in-memory checkpoint and reads the calls the stand-in
step saw. It prints one FLAG line for each point and exits 1 if one fails:
- interp-stop-routes-to-report: a stop in `parts` after start_run goes to `report` (the entries after the stop do not run),
  and finish_run gets the stop record with outcome null (a runner-made stop, GW9) and the report's answer (section 2, GW5);
- interp-tries-not-on-answer: an entry with `tries` 3 that answers `error` is called once, with tries 3 given to the runner
  call, which tries again only a call that got no answer (GW9);
- interp-now-per-step-run: two steps that read `$now` get two readings, and `$run_at` is one reading for the run (GW7);
- interp-pickup-other-file-refused: a thread that stopped under one file and is picked up under another runs no step (GW8);
- interp-body-too-large: a body over max_body_bytes is not sent, and the stop is `error` with outcome body_too_large (GW2);
- interp-report-named-by-ledger: finish_run sends the whole answer of the step ledger.report names (history before the
  writer too), and no report when the file has no ledger.report (GW22a);
- interp-schedule-from-ledger: start_run sends the values of ledger.scheduled_for and ledger.started_by, read at
  start_after, and null for a key the file leaves out (GW21), not the window answer's own fields;
- interp-state-key-ids-refused: an id that is a state key of the graph (STATE_KEYS) or starts with `_` is refused, inside a
  loop too; `Stop`, `stop_x`, `x_`, `decide` with no approval and workflows/morning-check.json run;
- interp-when-null-skips: a `when` on a step that was skipped (null), outside a loop, inside one, and on approval.after,
  skips its entry and the run finishes;
- interp-start-after-continues: a ledger.start_after step with on_false go_on or a `when` is refused, first by
  check_workflow.py and, behind a checker that accepts the file, by the interpreter's own guard; the default and on_false stop run;
- interp-effect-in-loop-refused: a file with an `effect` inside a loop is refused, first by check_workflow.py and, behind a checker
  that accepts the file, by the interpreter's own guard; one in `report` runs;
- interp-reads-bom-and-utf16: a workflow file with a BOM or in UTF-16, which the checker accepts, runs;
- interp-pickup-keeps-clean-stop: a run that stopped cleanly before it started (report_before_start) and then failed in report is
  picked up with its clean stop back, runs the failed report step again and ends with `STOPPED <outcome>`, exit 0 (GW37);
- interp-pickup-stop-conditions: the pick-up gives back the first entry of `parts` that stopped the run with the default on_false
  and a clean status (ok or empty), for a run that never started: not an ok step in front of it, a tool, a go_on entry or a skipped
  entry in front of it, not a crash before start_after (the pick-up runs on past it), and not a clean stop after start_run (GW37);
- interp-main-approval-after: main gives the runner's main the file's approval.after (`resume --listen` reads the wait's end from
  that step), and `approvals` for a file with no approval;
- interp-effect-runs: the effect of GW31 (begin_step before the around entry, finish_step after it: finished, failed for a
  stop in release_on, none for another stop; already_done, in_progress and stale stop with the words of `stops` and the around
  entry does not run; a refused begin_step or finish_step ends ledger_failed), with the ledger bodies equal to the on-call
  driver's in engines/oncall/tests/parity.json and the defaults of the file's keys (take_over_stale 1, the last step's name);
- interp-effect-when-skips: an effect whose `when` is skipped makes no claim, runs no around entry (one with no `when` of its
  own: the clause that skips the around entries with the effect) and finishes nothing;
- interp-start-run-decision: start_run's decision already_succeeded ends the run there (no later entry, no finish_run, exit 0,
  `STOPPED already_succeeded`), started, restarted and resumed go on, and an error answer is still a failure (GW35);
- interp-report-before-start: ledger.report_before_start true runs `report` (every entry, in order) for a clean stop (ok or
  empty, GW37b) at or before start_after with no ledger call and ends with the stop record (exit 0); any other status there (error,
  unavailable, precondition: GW37a, GW37b) ends with no report, no ledger call and exit 1; `end` there ends with no report; a run
  that started and then stops in its report still gets finish_run; an empty `report` leaves a clean stop ending as before; the key
  false or absent leaves a stop there ending with no report, and a run that does not stop is unchanged (GW37);
- interp-effect-picked-up: a failure at an around entry is picked up from the claim (begin_step is sent again);
- interp-first-failure-kept: of two stops in one run, finish_run gets the first failure, else the first clean stop (GW23), a
  stop in report goes to finish_run, and the pick-up runs the failed step again and then the rest of the run;
- interp-stopped-line-says-why: the stopped line of a failure ends with mc.step_stop_line of the step's answer;
- interp-finish-refused-after-stop: a run of workflows/morning-check.json whose write step crashes and whose ledger refuses
  finish_run exits 1 with one stopped line that holds the ledger's refusal and the write's cause (#148 part 9);
- interp-trimmed-loop-body: a map `in` value {"path": <loop id>, "keep", "drop"} gives project() of the loop's records (keep only,
  drop only, both), leaves the state's records as they were, leaves the key out for a path that does not resolve, and gives null for
  a loop that did not run (#276); a {"value": ...} is still a constant;
- interp-trimmed-loop-limit: under one max_body_bytes, a step that takes a loop whole is body_too_large and the same step with the
  trimmed form of the loop is sent (#276);
- interp-where-limit: three servers and a max_body_bytes between the body with one server's log record and the body with all three:
  a step that takes the whole `logs` loop is body_too_large for each server, and the trimmed form with a `where` on row.server
  equal to srv.server is sent with only that server's record (#276);
- interp-where-rules: a `where` keeps the records whose field equals what `equals` reads, and gives [] for an `equals` that is
  missing, null, a number or another case, and null for a loop that did not run, and still does with keep and drop beside it (#276);
- interp-plant-*: a plant for each point, a copy of interpreter.py with that rule broken, which the point must catch.
"""

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
ROOT = ENGINE.parent.parent
sys.path.insert(0, str(ENGINE))

import interpreter  # noqa: E402
import morning_check as mc  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402

# The runner's answer shape (top_level of step_runner.py), which mc.goes_on reads: exit code 0 and an output object
# with a status word and continue true.
OK = {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
ERROR = {"status": "error", "continue": False, "error": "planted"}
EMPTY = {"status": "empty", "continue": False, "exit_code": 0, "output": {"status": "empty", "continue": False, "outcome": "none"}}
NOT_ON = {**OK, "output": {"status": "ok", "continue": False}}  # ran clean and did not continue
LEDGER = "run-ledger"


def doc_of(parts, report):
    return {"schema": 1, "workflow": "morning-check", "trigger": {"manual": True}, "parts": parts, "report": report,
            "ledger": {"step": LEDGER, "start_after": "w", "run_key": "w.output.key",
                       **({"report": report[-1]["id"]} if report else {})}}  # GW22a: the last report entry is the report


class Steps:
    """The stand-in runner: the answer of each step name (OK when not given), and every call (name, body, tries)."""

    def __init__(self, answers=None):
        self.answers, self.calls = answers or {}, []

    def __call__(self, name, body, tries=1):
        self.calls.append((name, body, tries))
        return self.answers.get(name, {**OK, "output": {**OK["output"], "key": "k1"}} if name == "step-w" else OK)

    def names(self):
        return [c[0] if c[0] != LEDGER else f"{LEDGER}:{c[1].get('call')}" for c in self.calls]


def run(module, doc, steps, sha="sha-1", max_body_bytes=1000, conn=None, thread="t1"):
    """Runs the graph of `doc` until it ends or stops; returns (graph, config, the stop line or None)."""
    conn = conn or sqlite3.connect(":memory:", check_same_thread=False)
    graph = module.build_from(doc, sha, max_body_bytes)(steps, lambda tool, args: {}, thread).compile(
        checkpointer=SqliteSaver(conn))
    config = {"configurable": {"thread_id": thread}}
    try:
        graph.invoke({"request": {}}, config)
        return graph, config, None
    except mc.StepStopped as e:
        return graph, config, str(e)


def step_entry(id_, name=None, **more):
    return {"id": id_, "step": name or f"step-{id_}", **more}


def stop_routes_to_report(module):
    doc = doc_of([step_entry("w"), step_entry("s"), step_entry("x")], [step_entry("r")])
    steps = Steps({"step-s": ERROR})
    _, _, stopped = run(module, doc, steps)
    finish = [c[1] for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
    want = ["step-w", f"{LEDGER}:start_run", "step-s", "step-r", f"{LEDGER}:finish_run"]
    ok = (steps.names() == want and finish and finish[0]["stop"] == {"step": "s", "status": "error", "outcome": None}
          and finish[0]["report"] == OK and finish[0]["workflow_name"] == "morning-check" and stopped is not None)
    return ok, f"calls {steps.names()}, finish {finish[:1]}, stopped {stopped}"


def tries_not_on_answer(module):
    doc = doc_of([step_entry("w")], [step_entry("r", tries=3)])
    steps = Steps({"step-r": ERROR})
    run(module, doc, steps)
    rs = [c for c in steps.calls if c[0] == "step-r"]
    return len(rs) == 1 and rs[0][2] == 3, f"calls of step-r (name, tries): {[(c[0], c[2]) for c in rs]}"


def now_per_step_run(module):
    doc = doc_of([step_entry("w"), step_entry("a", **{"in": {"now": "$now", "run_at": "$run_at"}}),
                  step_entry("b", **{"in": {"now": "$now", "run_at": "$run_at"}})], [step_entry("r")])
    steps = Steps()
    ticks = iter(range(1000))
    saved = mc.now_utc
    mc.now_utc = lambda: f"2026-01-01T00:00:{next(ticks):02d}Z"
    try:
        run(module, doc, steps)
    finally:
        mc.now_utc = saved
    a = next(c[1] for c in steps.calls if c[0] == "step-a")
    b = next(c[1] for c in steps.calls if c[0] == "step-b")
    ok = a["now"] != b["now"] and a["run_at"] == b["run_at"] and a["now"] != a["run_at"]
    return ok, f"a {a}, b {b}"


def pickup_other_file_refused(module):
    doc = doc_of([step_entry("w")], [step_entry("r")])
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    run(module, doc, Steps({"step-r": ERROR}), sha="sha-1", conn=conn)
    steps = Steps()
    graph = module.build_from(doc, "sha-2", 1000)(steps, lambda tool, args: {}, "t1").compile(checkpointer=SqliteSaver(conn))
    config = {"configurable": {"thread_id": "t1"}}
    args = types.SimpleNamespace(resume_url=mc.RESUME_BASE, thread="t1")
    waits = list(graph.get_state(config).next)
    module.pick_up_of(doc)(graph, config, args)
    try:
        graph.invoke(None, config)
        stopped = None
    except mc.StepStopped as e:
        stopped = str(e)
    ok = waits == ["stopped"] and not steps.calls and stopped is not None and "another workflow file" in stopped
    return ok, f"waited at {waits}, calls {steps.names()}, stopped {stopped}"


def body_too_large(module):
    # every runner call is measured (GW2b), so the limit is over the ledger's bodies and under the body of `big`
    doc = doc_of([step_entry("w"), step_entry("big", **{"in": {"text": {"value": "x" * 2000}}, "on_false": "go_on"})],
                 [step_entry("r", **{"in": {"big": "big"}})])
    steps = Steps()
    graph, config, _ = run(module, doc, steps, max_body_bytes=1000)
    big = (graph.get_state(config).values or {}).get("big") or {}
    stop = module.stop_of("big", big)
    ok = "step-big" not in steps.names() and stop == {"step": "big", "status": "error", "outcome": "body_too_large"}
    return ok, f"calls {steps.names()}, stop {stop}"


# A file the checker accepts: step and tool names of steps.json and tools.json, start_after `w`.
W = {"id": "w", "step": "morning-check-run-window"}
WRITE = {"id": "r", "step": "morning-check-write-report-with-ledger"}


def file_of(parts, report, **more):
    return {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
            "ledger": {"step": "morning-check-run-ledger", "start_after": "w", "run_key": "$run_key"},
            "parts": parts, "report": report, **more}


def loop_of(id_, do):
    return {"id": id_, "for_each": "w.output.sets", "as": "s", "do": do}


def verdict(module, doc=None, path=None):
    """main on a file (`doc` written to a temporary file, or `path`) with the run itself stood in: (exit code, printed text);
    the code is "ran" when the file was accepted."""
    with tempfile.TemporaryDirectory() as d:
        if path is None:
            path = Path(d) / "workflow.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
        out, saved = io.StringIO(), mc.main_or_stopped
        mc.main_or_stopped = lambda *a, **k: "ran"
        try:
            with contextlib.redirect_stdout(out):
                code = module.main(["--workflow", str(path)])
        finally:
            mc.main_or_stopped = saved
    return code, out.getvalue()


def refused(got, word):
    """True when main printed one line {"stopped": "Not run: ..."} holding `word` and exited 1, as its other refusals do."""
    code, out = got
    lines = out.splitlines()
    try:
        said = json.loads(lines[0]).get("stopped", "") if len(lines) == 1 else ""
    except ValueError:
        said = ""
    return code == 1 and said.startswith("Not run:") and word in said


def verdicts(module, refuse, accept, word):
    """(ok, detail) for files that must be refused with `word` in the line and files that must run."""
    bad = [(n, verdict(module, **f)) for n, f in refuse if not refused(verdict(module, **f), word(n))]
    bad += [(n, verdict(module, **f)) for n, f in accept if verdict(module, **f)[0] != "ran"]
    return not bad, f"wrong: {bad[:3]}"


def with_stand_in_checker(module, work):
    """work() while the interpreter's checker is a stand-in that says ok for any file. The interpreter keeps its own refusals as a
    second guard behind check_workflow.py, and a file that the real checker refuses never reaches them."""
    with tempfile.TemporaryDirectory() as d:
        stand_in = Path(d) / "accepts_any_file.py"
        stand_in.write_text('print(\'{"status": "ok", "continue": true, "reasons": []}\')\n', encoding="utf-8")
        real = module.CHECKER
        module.CHECKER = stand_in
        try:
            return work()
        finally:
            module.CHECKER = real


def with_ledger(doc, **keys):
    """`doc` with its ledger's keys set (a value of None takes the key out)."""
    ledger = {**doc["ledger"], **keys}
    return {**doc, "ledger": {k: v for k, v in ledger.items() if v is not None}}


def report_named_by_ledger(module):
    answers = {f"step-{i}": {**OK, "output": {**OK["output"], "said": i}} for i in ("h", "r")}
    doc = doc_of([step_entry("w")], [step_entry("h"), step_entry("r")])
    got = {}
    for name, report in [("h", "h"), ("r", "r"), ("none", None)]:
        steps = Steps(answers)
        run(module, with_ledger(doc, report=report), steps)
        finish = [c[1] for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
        got[name] = finish[0]["report"] if len(finish) == 1 else f"finish_run calls: {len(finish)}"
    return got == {"h": answers["step-h"], "r": answers["step-r"], "none": None}, f"reports {got}"


def schedule_from_ledger(module):
    w = {**OK, "output": {**OK["output"], "key": "k1", "at": "T1", "by": "U1", "scheduled_for": "T0", "started_by": "U0"}}
    doc = doc_of([step_entry("w")], [step_entry("r")])
    got = {}
    for name, keys in [("named", {"scheduled_for": "w.output.at", "started_by": "w.output.by"}), ("left out", {})]:
        steps = Steps({"step-w": w})
        run(module, with_ledger(doc, **keys), steps)
        start = [c[1] for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "start_run"]
        got[name] = [(b.get("scheduled_for"), b.get("started_by")) for b in start]
    return got == {"named": [("T1", "U1")], "left out": [(None, None)]}, f"start_run (scheduled_for, started_by) {got}"


def state_key_ids_refused(module):
    ids = ["request", "stop", "answer", "resume_check", "call_check", "ran_out", "_run_at", "_x", "__end__"]
    refuse = [(i, {"doc": file_of([W, {"id": i, "step": "number-check"}], [WRITE])}) for i in ids]
    refuse.append(("stop", {"doc": file_of([W, loop_of("each", [{"id": "stop", "step": "number-check", "in": "s"}])], [WRITE])}))
    accept = [(i, {"doc": file_of([W, {"id": i, "step": "number-check"}], [WRITE])}) for i in ["Stop", "stop_x", "x_", "decide"]]
    accept.append(("morning-check.json", {"path": ROOT / "workflows" / "morning-check.json"}))
    # GW38: check_workflow.py refuses these ids first, so the interpreter's own refusal (the second guard) is reached only with a
    # checker that accepts the file. The real one is tested in test_engine_ids.py.
    return with_stand_in_checker(module, lambda: verdicts(module, refuse, accept, lambda n: f"a state key of the interpreter: {n}"))


def when_null_skips(module):
    shapes = [
        ("outside a loop", doc_of([step_entry("w"), step_entry("z", on_false="go_on"), step_entry("a", when="z"),
                                   step_entry("b", when="a")], [step_entry("r")]),
         {"step-z": NOT_ON}, ["step-w", f"{LEDGER}:start_run", "step-z", "step-r", f"{LEDGER}:finish_run"]),
        ("in a loop", doc_of([step_entry("w"), {"id": "each", "for_each": "w.output.items", "as": "it", "do": [
            step_entry("i1", on_false="go_on"), step_entry("i2", when="i1"), step_entry("i3", when="i2")]}], [step_entry("r")]),
         {"step-w": {**OK, "output": {**OK["output"], "key": "k1", "items": [1]}}, "step-i1": NOT_ON},
         ["step-w", f"{LEDGER}:start_run", "step-i1", "step-r", f"{LEDGER}:finish_run"]),
        ("approval.after", {**doc_of([step_entry("w"), step_entry("z", on_false="go_on")], [step_entry("r", when="z")]),
                            "approval": {"after": "r", "check": "approval-check-resume",
                                         "decide": "morning-check-approval-decide", "then": []}},
         {"step-z": NOT_ON}, ["step-w", f"{LEDGER}:start_run", "step-z", f"{LEDGER}:finish_run"]),
    ]
    bad = []
    for name, doc, answers, want in shapes:
        steps = Steps(answers)
        try:
            _, _, stopped = run(module, doc, steps)
        except Exception as e:  # noqa: BLE001 - a shape that raises is wrong, with the error's name
            stopped = f"raised {type(e).__name__}"
        if steps.names() != want or stopped is not None:
            bad.append((name, steps.names(), stopped))
    return not bad, f"wrong: {bad}"


def start_after_continues(module):
    refuse = [("go_on", {"doc": file_of([{**W, "on_false": "go_on"}], [WRITE])}),
              ("when", {"doc": file_of([{"id": "p", "step": "morning-check-list-servers"}, {**W, "when": "p"}], [WRITE])})]
    accept = [("default", {"doc": file_of([W], [WRITE])}), ("stop", {"doc": file_of([{**W, "on_false": "stop"}], [WRITE])})]
    # check_workflow.py refuses these files first (ledger-start-after), so the interpreter's own refusal is the second guard: it is
    # reached only with a checker that accepts the file. The real checker's refusal is tested in test_check_workflow.py.
    behind = with_stand_in_checker(module, lambda: verdicts(module, refuse, [], lambda n: "ledger.start_after w"))
    first = verdicts(module, refuse, accept, lambda n: "refused by check_workflow.py: ledger-start-after: ledger.start_after")
    return behind[0] and first[0], f"second guard {behind[1]}, checker {first[1]}"


def reads_bom_and_utf16(module):
    """A file the checker accepts with a BOM or in UTF-16 (a PowerShell 5 redirect) is run, not ended in a traceback."""
    text = json.dumps(file_of([W], [WRITE]))
    forms = [("bom", b"\xef\xbb\xbf" + text.encode("utf-8")), ("utf-16", b"\xff\xfe" + text.encode("utf-16-le"))]
    got = {}
    for name, data in forms:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "workflow.json"
            path.write_bytes(data)
            got[name] = verdict(module, path=path)[0]
    return got == {"bom": "ran", "utf-16": "ran"}, f"verdicts {got}"


REAL_EFFECT = {"key": "w.output.key", "around": ["r"], "stale_after_seconds": 300, "stops": {"already_done": "done", "in_progress": "busy"}}


def effect_in_loop_refused(module):
    do = [{"id": "i", "step": "number-check"}, {"id": "e", "effect": {**REAL_EFFECT, "around": ["i"], "step_name": "n"}}]
    refuse = [("loop", {"doc": file_of([W, loop_of("each", do)], [WRITE])}),
              ("refused file's loop", {"path": ROOT / "components" / "workflow-spec" / "tests" / "refused" / "path-effect--loop.json"})]
    accept = [("report", {"doc": file_of([W], [WRITE, {"id": "e", "effect": REAL_EFFECT}])}),
              ("morning-check.json", {"path": ROOT / "workflows" / "morning-check.json"})]
    # check_workflow.py refuses an effect in a loop first, so the interpreter's own refusal is the second guard (see start_after_continues).
    behind = with_stand_in_checker(module, lambda: verdicts(module, refuse, [], lambda n: "is an effect inside a loop"))
    first = verdicts(module, refuse, accept, lambda n: "refused by check_workflow.py: path-effect")
    return behind[0] and first[0], f"second guard {behind[1]}, checker {first[1]}"


# GW31, the effect: begin_step before the around entries, finish_step after them. A file of the interpreter's own: the run key and
# the request id come from `w`'s answer, the ledger answers come from the test, and the bodies are the on-call driver's (read back from
# the rows of engines/oncall/tests/parity.json, which the driver wrote).
def ledger_rows():
    """The driver's begin_step and finish_step bodies, and the begin_step's answer, from the rows of parity.json."""
    cases = json.loads((ROOT / "engines" / "oncall" / "tests" / "parity.json").read_text(encoding="utf-8"))["cases"]
    rows = [r for case in (cases.values() if isinstance(cases, dict) else cases) for r in case["ledger"]]
    begin = next(r for r in rows if r["call"]["call"] == "begin_step")
    finish = next(r for r in rows if r["call"]["call"] == "finish_step" and r["call"]["step_status"] == "finished")
    return begin, finish


def answer_of(status, continue_, **output):
    return {"status": status, "continue": continue_, "exit_code": 0, "output": {"status": status, "continue": continue_, **output}}


class EffectSteps(Steps):
    """Steps whose ledger answers begin_step and finish_step as the test says."""

    def __init__(self, begin, finish=None, answers=None):
        super().__init__(answers)
        self.begin, self.finish = begin, finish or answer_of("ok", True)

    def __call__(self, name, body, tries=1):
        if name == LEDGER and body.get("call") in ("begin_step", "finish_step"):
            self.calls.append((name, body, tries))
            return self.begin if body["call"] == "begin_step" else self.finish
        return super().__call__(name, body, tries)


def effect_doc(**effect):
    """The report `pre`, `sub` inside the effect `eff`, then `after`. The file leaves out take_over_stale and the step name."""
    spec = {"key": "w.output.request", "prefix": "submit:", "around": ["sub"], "stale_after_seconds": 900,
            "stops": {"already_done": "done_word", "in_progress": "busy_word"}, "release_on": ["refused_word", "bad_word"], **effect}
    return doc_of([step_entry("w")], [step_entry("pre"), step_entry("sub", "oncall-submit"), {"id": "eff", "effect": spec},
                                      step_entry("after")])


def effect_run(module, request, run_key, answers=None, begin=None, finish=None, doc=None):
    w = answer_of("ok", True, key=run_key, request=request)
    steps = EffectSteps(begin or answer_of("ok", True, decision="go", attempts=1), finish, {"step-w": w, **(answers or {})})
    _, _, stopped = run(module, doc or effect_doc(), steps)
    return steps, stopped


SUB = "oncall-submit"  # the step of `sub`, and so the step_name the file leaves out


def effect_runs(module):
    begin_row, finish_row = ledger_rows()
    request = begin_row["call"]["effect_key"].removeprefix("submit:")
    run_key = begin_row["call"]["run_key"]
    want_begin, want_finish = begin_row["call"], finish_row["call"]
    attempt = begin_row["answer"]["attempts"]
    GO = answer_of("ok", True, decision="go", attempts=attempt)
    stop_ = lambda outcome, status="error": answer_of(status, False, outcome=outcome)  # noqa: E731
    base = ["step-w", f"{LEDGER}:start_run", "step-pre", f"{LEDGER}:begin_step"]
    end = f"{LEDGER}:finish_run"
    # (name, begin answer, sub answer, finish answer, calls, finish_step status or None, the stop finish_run gets, stopped is a failure)
    shapes = [
        ("go, the last step continues", GO, None, None, base + [SUB, f"{LEDGER}:finish_step", "step-after", end], "finished",
         None, False),
        ("already_done", answer_of("ok", False, decision="already_done"), None, None, base + [end], None,
         {"step": "eff", "status": "ok", "outcome": "done_word"}, False),
        ("in_progress", answer_of("ok", False, decision="in_progress"), None, None, base + [end], None,
         {"step": "eff", "status": "ok", "outcome": "busy_word"}, False),
        ("stale, not taken over", answer_of("ok", False, decision="stale"), None, None, base + [end], None,
         {"step": "eff", "status": "ok", "outcome": "busy_word"}, False),
        ("a stop in release_on", GO, stop_("refused_word"), None, base + [SUB, f"{LEDGER}:finish_step", end], "failed",
         {"step": "sub", "status": "error", "outcome": "refused_word"}, True),
        ("another stop", GO, stop_("failed_word"), None, base + [SUB, end], None,
         {"step": "sub", "status": "error", "outcome": "failed_word"}, True),
        ("a stop with no output", GO, {"status": "error", "continue": False, "error": "died"}, None, base + [SUB, end], None,
         {"step": "sub", "status": "error", "outcome": None}, True),
        ("a refused finish_step", GO, None, stop_("x"), base + [SUB, f"{LEDGER}:finish_step", end], "finished",
         {"step": "eff", "status": "error", "outcome": "ledger_failed"}, True),
        ("a refused finish_step after a release", GO, stop_("bad_word"), stop_("x"), base + [SUB, f"{LEDGER}:finish_step", end],
         "failed", {"step": "eff", "status": "error", "outcome": "ledger_failed"}, True),
        ("a begin_step that is refused", {"status": "error", "continue": False, "error": "down"}, None, None, base + [end], None,
         {"step": "eff", "status": "error", "outcome": "ledger_failed"}, True),
    ]
    bad = []
    for name, begin, sub, finish, calls, status, stop, failure in shapes:
        steps, stopped = effect_run(module, request, run_key, {SUB: sub} if sub else None, begin, finish)
        sent = {c[1]["call"]: c[1] for c in steps.calls if c[0] == LEDGER}
        problems = []
        if steps.names() != calls:
            problems.append(f"calls {steps.names()}")
        if sent.get("begin_step") != want_begin:
            problems.append(f"begin_step body {sent.get('begin_step')}")
        if status and sent.get("finish_step") != {**want_finish, "step_status": status}:
            problems.append(f"finish_step body {sent.get('finish_step')}")
        if sent.get("finish_run", {}).get("stop") != stop:
            problems.append(f"finish_run stop {sent.get('finish_run', {}).get('stop')}")
        if (stopped is not None) != failure:
            problems.append(f"stopped {stopped}")
        if problems:
            bad.append((name, problems))
    # take_over_stale 0 in the file is sent as 0, and a step_name in the file is sent in place of the last step's
    steps, _ = effect_run(module, request, run_key, doc=effect_doc(take_over_stale=0, step_name="lab-step"))
    sent = next(c[1] for c in steps.calls if c[0] == LEDGER and c[1]["call"] == "begin_step")
    if (sent["take_over_stale"], sent["step_name"]) != (0, "lab-step"):
        bad.append(("file's take_over_stale and step_name", sent))
    return not bad, f"wrong: {bad[:3]}"


def end_skips_report(module):
    """GW34: a stop of an entry with on_false end goes straight to finish_run with the stop record and report null, and no entry
    of `report` runs. The same stop of an entry with the default word goes on to the report."""
    ended = doc_of([step_entry("w"), step_entry("s", on_false="end"), step_entry("x")], [step_entry("r")])
    steps = Steps({"step-s": ERROR})
    _, _, stopped = run(module, ended, steps)
    finish = [c[1] for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
    want = ["step-w", f"{LEDGER}:start_run", "step-s", f"{LEDGER}:finish_run"]
    ok = (steps.names() == want and finish and finish[0]["stop"] == {"step": "s", "status": "error", "outcome": None}
          and finish[0]["report"] is None and stopped is not None)
    return ok, f"calls {steps.names()}, finish {finish[:1]}, stopped {stopped}"


def report_before_start(module):
    """GW37: with ledger.report_before_start true, a clean stop (status ok or empty, GW37b) with the default on_false at or before
    start_after runs the `report` entries, all of them in order, with no start_run and no finish_run, and the run ends with the stop
    record (exit 0). Any other status there (error, unavailable, precondition: GW37a, GW37b) ends the run with no report, no ledger
    call and exit 1. `end` there still ends the run with no report. A run that started and then stops in its report still gets
    finish_run. An empty `report` leaves the key with nothing to do. With the key false or left out a stop there ends the run with
    no report, and a run that does not stop still goes through start_run and finish_run."""
    quiet = answer_of("ok", False, outcome="quiet_hour")
    empty = answer_of("empty", False, outcome="quiet_hour")
    unavailable, precondition = answer_of("unavailable", False), answer_of("precondition", False)
    start, finish = f"{LEDGER}:start_run", f"{LEDGER}:finish_run"
    quiet_stop = {"step": "pre", "status": "ok", "outcome": "quiet_hour"}
    r_error = {"step": "r", "status": "error", "outcome": None}

    def doc(flag, reports=("r",), **pre):
        d = doc_of([step_entry("pre", **pre), step_entry("w"), step_entry("x")], [step_entry(r) for r in reports])
        if flag is not None:
            d["ledger"]["report_before_start"] = flag
        return d

    shapes = [  # (name, the file, the answers, the calls, the stop of the state, clean stop line, exit code, stopped line is None)
        ("flag on, default stop before start_after", doc(True), {"step-pre": quiet}, ["step-pre", "step-r"], quiet_stop,
         "STOPPED quiet_hour", 0, True),
        ("flag on, end before start_after", doc(True, on_false="end"), {"step-pre": quiet}, ["step-pre"], quiet_stop,
         "STOPPED quiet_hour", 0, True),
        ("flag on, default stop at start_after itself", doc(True), {"step-w": answer_of("ok", False, outcome="quiet_hour")},
         ["step-pre", "step-w", "step-r"], {"step": "w", "status": "ok", "outcome": "quiet_hour"}, "STOPPED quiet_hour", 0, True),
        ("flag on, error before start_after (GW37a)", doc(True), {"step-pre": ERROR}, ["step-pre"],
         {"step": "pre", "status": "error", "outcome": None}, None, None, False),
        ("flag on, a stop and then an error in report", doc(True), {"step-pre": quiet, "step-r": ERROR}, ["step-pre", "step-r"],
         {"step": "r", "status": "error", "outcome": None}, None, None, False),
        ("flag on, empty before start_after (GW37b)", doc(True), {"step-pre": empty}, ["step-pre", "step-r"],
         {"step": "pre", "status": "empty", "outcome": "quiet_hour"}, "STOPPED quiet_hour", 0, True),
        ("flag on, unavailable before start_after (GW37b)", doc(True), {"step-pre": unavailable}, ["step-pre"],
         {"step": "pre", "status": "unavailable", "outcome": None}, None, None, False),
        ("flag on, precondition before start_after (GW37b)", doc(True), {"step-pre": precondition}, ["step-pre"],
         {"step": "pre", "status": "precondition", "outcome": None}, None, None, False),
        ("flag on, a report of two entries runs both in order", doc(True, reports=("r", "r2")), {"step-pre": quiet},
         ["step-pre", "step-r", "step-r2"], quiet_stop, "STOPPED quiet_hour", 0, True),
        ("flag on, an empty report", doc(True, reports=()), {"step-pre": quiet},
         ["step-pre"], quiet_stop, "STOPPED quiet_hour", 0, True),
        ("flag on, a started run fails in report still finishes", doc(True), {"step-r": ERROR},
         ["step-pre", "step-w", start, "step-x", "step-r", finish], r_error, None, None, False),
        ("flag on, a started run stops clean in report still finishes", doc(True), {"step-r": quiet},
         ["step-pre", "step-w", start, "step-x", "step-r", finish], {"step": "r", "status": "ok", "outcome": "quiet_hour"},
         "STOPPED quiet_hour", 0, True),
        ("flag on, a run that does not stop",doc(True), {},["step-pre", "step-w", start, "step-x", "step-r", finish], None, None,
         None, True),
        ("flag off", doc(False), {"step-pre": quiet}, ["step-pre"], quiet_stop, "STOPPED quiet_hour", 0, True),
        ("flag absent", doc(None), {"step-pre": quiet}, ["step-pre"], quiet_stop, "STOPPED quiet_hour", 0, True),
    ]
    bad = []
    for name, d, answers, calls, stop, line, code_wanted, clean in shapes:
        steps = Steps(answers)
        graph, config, stopped = run(module, d, steps)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module.ended(graph, config) if stopped is None else None
        last = out.getvalue().strip().splitlines()[-1:] or [None]
        values = graph.get_state(config).values or {}
        if (steps.names() != calls or (stopped is None) != clean or values.get("stop") != stop
                or (line is not None and (code != code_wanted or last != [line]))):
            bad.append((name, steps.names(), stopped, values.get("stop"), code, last))
    return not bad, f"wrong: {bad[:2]}"


def effect_when_skips(module):
    """An effect whose `when` is skipped makes no claim, runs no around entry and finishes nothing."""
    spec = effect_doc()["report"][2]["effect"]
    # `sub` has no `when` of its own: only the effect's skip keeps it from running (the clause of entry_node that reads the marker)
    doc = doc_of([step_entry("w")], [step_entry("z", on_false="go_on"), step_entry("sub", SUB),
                                     {"id": "eff", "when": "z", "effect": spec}])
    steps, stopped = effect_run(module, "req", "key1", {"step-z": NOT_ON}, doc=doc)
    want = ["step-w", f"{LEDGER}:start_run", "step-z", f"{LEDGER}:finish_run"]
    return steps.names() == want and stopped is None, f"calls {steps.names()}, stopped {stopped}"


class StartSteps(Steps):
    """Steps whose ledger answers start_run as the test says."""

    def __init__(self, start):
        super().__init__()
        self.start = start

    def __call__(self, name, body, tries=1):
        if name == LEDGER and body.get("call") == "start_run":
            self.calls.append((name, body, tries))
            return self.start
        return super().__call__(name, body, tries)


def start_run_decision(module):
    """GW35: start_run's decision is read. already_succeeded (status ok, continue false) ends the run there: no later entry, no
    finish_run, exit 0 with the stop word already_succeeded. started, restarted and resumed go on to the end of the run, and a
    start_run that errors still stops the run as a failure."""
    doc = doc_of([step_entry("w"), step_entry("x")], [step_entry("r")])
    start, finish = f"{LEDGER}:start_run", f"{LEDGER}:finish_run"
    full = ["step-w", start, "step-x", "step-r", finish]
    shapes = [  # (name, start_run's answer, the calls, stopped line is None, the stop of the state, the last line printed)
        ("already_succeeded", answer_of("ok", False, decision="already_succeeded"), ["step-w", start], True,
         {"step": "start_run", "status": "ok", "outcome": "already_succeeded"}, "STOPPED already_succeeded"),
        ("started", answer_of("ok", True, decision="started"), full, True, None, None),
        ("restarted", answer_of("ok", True, decision="restarted"), full, True, None, None),
        ("resumed", answer_of("ok", True, decision="resumed"), full, True, None, None),
        ("an error", {"status": "error", "continue": False, "error": "down"}, ["step-w", start], False, None, None),
    ]
    bad = []
    for name, answer, calls, clean, stop, line in shapes:
        steps = StartSteps(answer)
        graph, config, stopped = run(module, doc, steps)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module.ended(graph, config) if stopped is None else None
        last = out.getvalue().strip().splitlines()[-1:] or [None]
        values = graph.get_state(config).values or {}
        if (steps.names() != calls or (stopped is None) != clean or values.get("stop") != stop
                or (line is not None and (code != 0 or last != [line]))):
            bad.append((name, steps.names(), stopped, values.get("stop"), code, last))
    return not bad, f"wrong: {bad[:2]}"


def effect_picked_up(module):
    """A stop at an around entry, at the claim's own node (a refused finish_step) or at the claim is picked up from the claim:
    begin_step is sent again (#123 C83.3: the stop at the effect's node is the second shape)."""
    doc = effect_doc()
    first_runs = [("a stop at the around entry", None, {SUB: answer_of("error", False, outcome="x")}),
                  ("a refused finish_step", answer_of("error", False, outcome="x"), {})]
    want = [f"{LEDGER}:start_run", f"{LEDGER}:begin_step", SUB, f"{LEDGER}:finish_step", "step-after", f"{LEDGER}:finish_run"]
    bad = []
    for name, finish, answers in first_runs:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        steps = EffectSteps(answer_of("ok", True, decision="go", attempts=1), finish,
                            {"step-w": answer_of("ok", True, key="k1", request="r1"), **answers})
        run(module, doc, steps, conn=conn)
        later = EffectSteps(answer_of("ok", True, decision="go", attempts=2), None, {})
        graph = module.build_from(doc, "sha-1", 1000)(later, lambda tool, args: {}, "t1").compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": "t1"}}
        module.pick_up_of(doc)(graph, config, types.SimpleNamespace(resume_url=mc.RESUME_BASE, thread="t1"))
        try:
            graph.invoke(None, config)
            line = None
        except mc.StepStopped as e:
            line = str(e)
        if later.names() != want or line is not None:
            bad.append((name, later.names(), line))
    return not bad, f"calls {bad[:2]}"


def pick_up(module, doc, conn):
    """The pick-up of a thread that stopped (`run` with the same --thread): the calls it makes and its stop line."""
    steps = Steps()
    graph = module.build_from(doc, "sha-1", 1000)(steps, lambda tool, args: {}, "t1").compile(checkpointer=SqliteSaver(conn))
    config = {"configurable": {"thread_id": "t1"}}
    module.pick_up_of(doc)(graph, config, types.SimpleNamespace(resume_url=mc.RESUME_BASE, thread="t1"))
    try:
        graph.invoke(None, config)
        return steps, None
    except mc.StepStopped as e:
        return steps, str(e)


def pickup_keeps_clean_stop(module):
    """GW37: a run that stopped cleanly before it started went on to report, and a failure there replaced the clean stop in the state.
    The pick-up runs the failed report step again with no start_run, and ends as the first run would have: `STOPPED <outcome>`, exit 0,
    with the clean stop back in the state. A pick-up whose report step fails again stays at the failure."""
    quiet = answer_of("ok", False, outcome="quiet_hour")
    quiet_stop = {"step": "pre", "status": "ok", "outcome": "quiet_hour"}
    doc = doc_of([step_entry("pre"), step_entry("w"), step_entry("x")], [step_entry("r"), step_entry("r2")])
    doc["ledger"]["report_before_start"] = True
    bad = []
    for name, later, want_calls, want_stop, want_line in [
            ("report step succeeds", {}, ["step-r", "step-r2"], quiet_stop, "STOPPED quiet_hour"),
            ("report step fails again", {"step-r": ERROR}, ["step-r"], {"step": "r", "status": "error", "outcome": None}, None)]:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        run(module, doc, Steps({"step-pre": quiet, "step-r": ERROR}), conn=conn)
        steps = Steps(later)
        graph = module.build_from(doc, "sha-1", 1000)(steps, lambda tool, args: {}, "t1").compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": "t1"}}
        module.pick_up_of(doc)(graph, config, types.SimpleNamespace(resume_url=mc.RESUME_BASE, thread="t1"))
        try:
            graph.invoke(None, config)
        except mc.StepStopped:
            pass
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module.ended(graph, config) if want_line else None
        last = out.getvalue().strip().splitlines()[-1:] or [None]
        stop = (graph.get_state(config).values or {}).get("stop")
        if steps.names() != want_calls or stop != want_stop or (want_line is not None and (code != 0 or last != [want_line])):
            bad.append((name, steps.names(), stop, code, last))
    return not bad, f"wrong: {bad[:2]}"


def pickup_stop_conditions(module):
    """GW37: clean_stop_before_start gives back the first entry of `parts` that stopped the run with the default on_false and a clean
    status, only for a run that never started. Each shape is a first run that stops clean (or crashes) and then fails in report (or
    before start_after), and a pick-up, where each condition of that rule picks the wrong stop or none if it is missing: a clean
    stop after an ok step (goes_on), a clean stop with status empty (CLEAN), a tool and a go_on entry and a skipped entry in front
    of the stop (step, on_false, a dict answer), a crash before start_after that the pick-up runs on past (a clean status), and a
    clean stop after start_run, where the failed report is run again and finish_run gets no stop (never started)."""
    quiet = answer_of("ok", False, outcome="quiet_hour")
    empty = answer_of("empty", False, outcome="quiet_hour")
    quiet_stop = {"step": "pre", "status": "ok", "outcome": "quiet_hour"}
    empty_stop = {"step": "pre", "status": "empty", "outcome": "quiet_hour"}
    start, finish = f"{LEDGER}:start_run", f"{LEDGER}:finish_run"
    tool_answer = answer_of("ok", False)

    def doc_with(*parts):
        d = doc_of([*parts, step_entry("w"), step_entry("x")], [step_entry("r"), step_entry("r2")])
        d["ledger"]["report_before_start"] = True
        return d

    def pre(**more):
        return step_entry("pre", **more)

    def started_doc():  # the stopping entry comes after start_after, so the run has started when it stops
        d = doc_with()
        d["parts"] = [step_entry("w"), pre(), step_entry("x")]
        return d

    shapes = [  # (name, the file, the first run's answers, the pick-up's calls, the stop kept, finish_run's stops, the last line)
        ("clean stop after an ok step", doc_with(step_entry("a"), pre()), {"step-pre": quiet, "step-r": ERROR},
         ["step-r", "step-r2"], quiet_stop, [], "STOPPED quiet_hour"),
        ("clean stop with status empty", doc_with(pre()), {"step-pre": empty, "step-r": ERROR},
         ["step-r", "step-r2"], empty_stop, [], "STOPPED quiet_hour"),
        ("a tool that did not continue before the stop", doc_with({"id": "t", "tool": "list_things"}, pre()),
         {"step-pre": quiet, "step-r": ERROR}, ["step-r", "step-r2"], quiet_stop, [], "STOPPED quiet_hour"),
        ("a go_on entry that did not continue before the stop", doc_with(step_entry("g", on_false="go_on"), pre()),
         {"step-g": quiet, "step-pre": quiet, "step-r": ERROR}, ["step-r", "step-r2"], quiet_stop, [], "STOPPED quiet_hour"),
        ("a skipped entry before the stop", doc_with(step_entry("sk", when="nowhere"), pre()),
         {"step-pre": quiet, "step-r": ERROR}, ["step-r", "step-r2"], quiet_stop, [], "STOPPED quiet_hour"),
        ("a crash before start_after goes on when the step answers", doc_with(pre()), {"step-pre": ERROR},
         ["step-pre", "step-w", start, "step-x", "step-r", "step-r2", finish], None, [None], None),
        ("a clean stop after start_run is not given back", started_doc(),
         {"step-pre": quiet, "step-r": ERROR}, [start, "step-r", "step-r2", finish], None, [None], None),
    ]
    bad = []
    for name, d, first, calls, want_stop, want_finish, want_line in shapes:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        lite = lambda tool, args: tool_answer  # noqa: E731 - the stand-in Lite: every tool says ok and does not continue

        def graph_of(steps):
            return module.build_from(d, "sha-1", 1000)(steps, lite, "t1").compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": "t1"}}
        try:
            graph_of(Steps(first)).invoke({"request": {}}, config)
        except mc.StepStopped:
            pass
        steps = Steps()
        graph = graph_of(steps)
        module.pick_up_of(d)(graph, config, types.SimpleNamespace(resume_url=mc.RESUME_BASE, thread="t1"))
        stopped = None
        try:
            graph.invoke(None, config)
        except mc.StepStopped as e:
            stopped = str(e)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            module.ended(graph, config) if stopped is None else None
        last = out.getvalue().strip().splitlines()[-1:]
        stop = (graph.get_state(config).values or {}).get("stop")
        sent = [c[1].get("stop") for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
        if (steps.names() != calls or stop != want_stop or sent != want_finish or stopped is not None
                or (want_line is not None and last != [want_line])):
            bad.append((name, steps.names(), stop, sent, stopped, last))
    return not bad, f"wrong: {bad[:2]}"


def main_passes_approval_after(module):
    """main gives the runner's main the file's approval.after, which `resume --listen` reads the wait's end from, and the state
    key `approvals` for a file with no approval."""
    def after_of(doc):
        seen, saved = {}, mc.main_or_stopped
        mc.main_or_stopped = lambda *a, **k: seen.update(k) or 0
        try:
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "workflow.json"
                path.write_text(json.dumps(doc), encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    code = module.main(["--workflow", str(path)])
        finally:
            mc.main_or_stopped = saved
        return code, seen.get("after")
    gate = {"id": "gate", "step": "morning-check-list-servers"}
    approval = {"after": "gate", "check": "approval-check-resume", "decide": "morning-check-approval-decide", "then": []}
    got = with_stand_in_checker(module, lambda: [after_of({**file_of([W], [WRITE, gate]), "approval": approval}),
                                                 after_of(file_of([W], [WRITE]))])
    return got == [(0, "gate"), (0, "approvals")], f"(exit code, after): {got}"


def first_failure_kept(module):
    doc = doc_of([step_entry("w"), step_entry("x"), step_entry("y")], [step_entry("h"), step_entry("r")])
    start, finish = f"{LEDGER}:start_run", f"{LEDGER}:finish_run"
    rest = [start, "step-x", "step-y", "step-h", "step-r", finish]
    shapes = [  # (name, answers, the first run's calls, the stop finish_run gets, the pick-up's calls)
        ("x error", {"step-x": ERROR}, ["step-w", start, "step-x", "step-h", "step-r", finish], "x", rest),
        ("r error", {"step-r": ERROR}, ["step-w", *rest], "r", [start, "step-r", finish]),
        ("x error, r empty", {"step-x": ERROR, "step-r": EMPTY}, ["step-w", start, "step-x", "step-h", "step-r", finish], "x",
         rest),
        ("x error, r error", {"step-x": ERROR, "step-r": ERROR}, ["step-w", start, "step-x", "step-h", "step-r", finish], "x",
         rest),
        ("x error, h error", {"step-x": ERROR, "step-h": ERROR}, ["step-w", start, "step-x", "step-h", finish], "x", rest),
        ("x empty, r error", {"step-x": EMPTY, "step-r": ERROR}, ["step-w", start, "step-x", "step-h", "step-r", finish], "r",
         [start, "step-r", finish]),
    ]
    bad = []
    for name, answers, calls, stop_step, again in shapes:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        steps = Steps(answers)
        _, _, stopped = run(module, doc, steps, conn=conn)
        sent = [c[1].get("stop") for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
        later, line = pick_up(module, doc, conn)
        sent_again = [c[1].get("stop") for c in later.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
        if (steps.names() != calls or sent[-1:] != [{"step": stop_step, "status": "error", "outcome": None}]
                or stopped is None or later.names() != again or sent_again != [None] or line is not None):
            bad.append((name, steps.names(), sent, stopped, later.names(), sent_again, line))
    # #123 C83.3: a begin_step that stops the claim does not replace the failure of an earlier entry (the first failure is kept)
    answers = {"step-w": answer_of("ok", True, key="k1", request="r1"), "step-x": ERROR}
    steps = EffectSteps(answer_of("ok", False, decision="in_progress"), None, answers)
    after_failure = {**effect_doc(), "parts": [step_entry("w"), step_entry("x")]}
    _, _, stopped = run(module, after_failure, steps)
    sent = [c[1].get("stop") for c in steps.calls if c[0] == LEDGER and c[1].get("call") == "finish_run"]
    if sent[-1:] != [{"step": "x", "status": "error", "outcome": None}]:
        bad.append(("a failure, then a begin_step stop", steps.names(), sent, stopped))
    return not bad, f"wrong: {bad[:2]}"


def stopped_line_says_why(module):
    _, _, stopped = run(module, doc_of([step_entry("w"), step_entry("x")], [step_entry("r")]), Steps({"step-x": ERROR}))
    return stopped is not None and stopped.startswith("Stopped at x: ") and stopped.endswith(": planted"), f"stopped {stopped}"


class RefusingLedger(Steps):
    """The stand-in runner with a ledger that refuses finish_run, and a write step that crashes with its own cause."""

    def __call__(self, name, body, tries=1):
        answer = super().__call__(name, body, tries)
        if name == LEDGER and body.get("call") == "finish_run":
            return {"status": "error", "continue": False, "error": "ledger refused finish"}
        return answer


def finish_refused_after_stop(module):
    """#148 part 9: the write step of workflows/morning-check.json crashes and the ledger then refuses finish_run: exit 1 with one
    stopped line that holds the ledger's refusal and the write's cause; a run with no stop keeps the refusal alone."""
    doc = json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
    write = "morning-check-write-report-with-ledger"
    steps = RefusingLedger({write: {"status": "error", "continue": False, "error": "write crashed"}})
    _, _, stopped = run(module, doc, steps)
    calls = [c[1].get("call") for c in steps.calls if c[0] == LEDGER]
    alone = RefusingLedger()
    _, _, plain = run(module, doc, alone)
    ok = (stopped is not None and stopped.startswith("Run not finished: ") and "ledger refused finish" in stopped
          and "Stopped at write: " in stopped and stopped.endswith(": write crashed") and "finish_run" in calls
          and plain is not None and plain.startswith("Run not finished: ") and "Stopped at" not in plain)
    return ok, f"stopped {stopped}, plain {plain}, ledger calls {calls}"


def trimmed_loop_body(module):
    """#276: a map `in` value {"path": <loop id>, "keep": ..., "drop": ...} gives project() of the loop's records, for keep only,
    drop only and both; the state's records are the same after the call; the key is left out when the path does not resolve; a
    {"value": ...} is a constant still; and a loop that did not run (a stop before it) gives null, as a plain path does."""
    project = module.project_records.project
    sets = [{"n": 1}, {"n": 2}]
    loop = {"id": "l", "for_each": "w.output.sets", "as": "s", "do": [step_entry("a"), step_entry("b")]}
    trims = {"keep": {"path": "l", "keep": ["s", "a"]}, "drop": {"path": "l", "drop": ["b.output.status", "a.exit_code"]},
             "both": {"path": "l", "keep": ["s", "a"], "drop": ["a.output.status"]}, "plain": "l", "const": {"value": [1]},
             "gone": {"path": "w.nope", "keep": ["s"]}}
    doc = doc_of([step_entry("w"), loop], [step_entry("r", **{"in": trims})])
    steps = Steps({"step-w": {**OK, "output": {**OK["output"], "key": "k1", "sets": sets}}})
    graph, config, _ = run(module, doc, steps, max_body_bytes=100000)
    state = (graph.get_state(config).values or {}).get("l")
    untrimmed = [{"s": s, "a": OK, "b": OK} for s in sets]
    body = next((c[1] for c in steps.calls if c[0] == "step-r"), {})
    want = {"keep": project(state, ["s", "a"], None), "drop": project(state, None, ["b.output.status", "a.exit_code"]),
            "both": project(state, ["s", "a"], ["a.output.status"]), "plain": state, "const": [1]}
    changed = (body.get("keep") != untrimmed and body.get("drop") != untrimmed and body.get("both") != untrimmed
               and all(set(r) == {"s", "a"} for r in body.get("keep") or []))
    # a loop that did not run: a stop before it, so there is no state for `l` and every trimmed form of it is null
    stopped = Steps({"step-s": ERROR})
    run(module, doc_of([step_entry("w"), step_entry("s"), loop], [step_entry("r", **{"in": trims})]), stopped)
    after_stop = next((c[1] for c in stopped.calls if c[0] == "step-r"), {})
    ok = (body == want and state == untrimmed and changed and "gone" not in body
          and after_stop.get("keep") is None and after_stop.get("both") is None and after_stop.get("plain") is None
          and "keep" in after_stop)
    return ok, f"body {json.dumps(body)[:300]}, state kept {state == untrimmed}, after a stop {json.dumps(after_stop)[:200]}"


def trimmed_loop_limit(module):
    """#276: the whole records of a loop in a step's `in` put its body over max_body_bytes (the step is not sent, body_too_large),
    and the trimmed form of the same loop, under the same limit, is sent. (On a recorded night the build's whole `servers` and
    `logs` are larger than the whole write, so no limit separates the two files there: test_trimmed_night.py.)"""
    loop = {"id": "l", "for_each": "w.output.sets", "as": "s", "do": [step_entry("a")]}
    answers = {"step-w": {**OK, "output": {**OK["output"], "key": "k1", "sets": [{"n": 1}, {"n": 2}, {"n": 3}]}},
               "step-a": {**OK, "output": {**OK["output"], "text": "x" * 500}}}
    got = {}
    for name, given in (("whole", "l"), ("trimmed", {"path": "l", "keep": ["s"]})):
        steps = Steps(answers)
        graph, config, _ = run(module, doc_of([step_entry("w"), loop], [step_entry("r", **{"in": {"records": given}})]), steps,
                               max_body_bytes=1000)
        stop = module.stop_of("r", (graph.get_state(config).values or {}).get("r"))
        got[name] = ("step-r" in steps.names(), stop["outcome"])
    ok = got == {"whole": (False, "body_too_large"), "trimmed": (True, None)}
    return ok, f"sent and outcome of r: {got}"


def where_limit(module):
    """#276: three servers, a `logs` loop with a record for each, and a step in the `servers` loop that takes the logs. Under a
    max_body_bytes between the body with one server's record and the body with all three, the whole loop makes every call
    body_too_large, and the trimmed form with a `where` on row.server sends each call with only the records of its own server."""
    servers = [{"server": "s1"}, {"server": "s2"}, {"server": "s3"}]
    logs = {"id": "logs", "for_each": "w.output.sets", "as": "row", "do": [step_entry("a")]}
    answers = {"step-w": {**OK, "output": {**OK["output"], "key": "k1", "sets": servers}},
               "step-a": {**OK, "output": {**OK["output"], "text": "x" * 500}}}
    own = {"path": "logs", "where": {"field": "row.server", "equals": "srv.server"}}
    got = {}
    for name, given in (("whole", "logs"), ("where", own)):
        loop = {"id": "servers", "for_each": "w.output.sets", "as": "srv",
                "do": [step_entry("g", **{"in": {"server": "srv.server", "logs": given}})]}
        steps = Steps(answers)
        run(module, doc_of([step_entry("w"), logs, loop], [step_entry("r")]), steps, max_body_bytes=1200)
        bodies = [c[1] for c in steps.calls if c[0] == "step-g"]
        got[name] = [(b.get("server"), [r["row"]["server"] for r in b.get("logs") or []]) for b in bodies]
    ok = got == {"whole": [], "where": [("s1", ["s1"]), ("s2", ["s2"]), ("s3", ["s3"])]}
    return ok, f"calls of g and the servers of the records in each: {got}"


def where_rules(module):
    """#276: a `where` keeps the records whose field equals what `equals` reads, in the loop's order and with their other parts,
    and gives [] when `equals` reads a name that is missing, null or not text (an exact string match, so 5 is not "5"). A loop
    that did not run gives null, with or without `where`."""
    sets = [{"k": "a"}, {"k": "b"}, {"k": "a"}]
    loop = {"id": "l", "for_each": "w.output.sets", "as": "s", "do": [step_entry("a")]}
    where = {"field": "s.k", "equals": "w.output.want"}
    mine = {"mine": {"path": "l", "where": where}, "cut": {"path": "l", "keep": ["s", "a"], "drop": ["a.output.status"], "where": where}}
    got, cut = {}, None
    for name, want in (("text", {"want": "a"}), ("missing", {}), ("null", {"want": None}), ("number", {"want": 5}), ("other", {"want": "A"})):
        steps = Steps({"step-w": {**OK, "output": {**OK["output"], "key": "k1", "sets": sets, **want}}})
        run(module, doc_of([step_entry("w"), loop], [step_entry("r", **{"in": mine})]), steps, max_body_bytes=100000)
        sent = next((c[1] for c in steps.calls if c[0] == "step-r"), {})
        got[name] = sent.get("mine")
        if name == "text":
            cut = sent.get("cut")  # keep and drop beside where: the where still drops the record of "b" (a plant that skips where gives 3)
    own = [{"s": {"k": "a"}, "a": OK}, {"s": {"k": "a"}, "a": OK}]
    stopped = Steps({"step-s": ERROR})
    run(module, doc_of([step_entry("w"), step_entry("s"), loop], [step_entry("r", **{"in": mine})]), stopped)
    after_stop = next((c[1] for c in stopped.calls if c[0] == "step-r"), {})
    want_cut = module.project_records.project(own, ["s", "a"], ["a.output.status"])
    ok = (got == {"text": own, "missing": [], "null": [], "number": [], "other": []} and after_stop == {"mine": None, "cut": None}
          and len(want_cut) == 2 and cut == want_cut and cut != own)
    return ok, f"mine for each equals {json.dumps(got)[:300]}, with keep and drop {json.dumps(cut)[:300]}, after a stop {after_stop}"


POINTS = [("interp-stop-routes-to-report", stop_routes_to_report), ("interp-tries-not-on-answer", tries_not_on_answer),
          ("interp-now-per-step-run", now_per_step_run), ("interp-pickup-other-file-refused", pickup_other_file_refused),
          ("interp-body-too-large", body_too_large), ("interp-report-named-by-ledger", report_named_by_ledger),
          ("interp-schedule-from-ledger", schedule_from_ledger),
          ("interp-state-key-ids-refused", state_key_ids_refused), ("interp-when-null-skips", when_null_skips),
          ("interp-start-after-continues", start_after_continues), ("interp-effect-in-loop-refused", effect_in_loop_refused),
          ("interp-first-failure-kept", first_failure_kept), ("interp-stopped-line-says-why", stopped_line_says_why),
          ("interp-finish-refused-after-stop", finish_refused_after_stop),
          ("interp-effect-runs", effect_runs), ("interp-effect-when-skips", effect_when_skips),
          ("interp-effect-picked-up", effect_picked_up), ("interp-end-skips-report", end_skips_report),
          ("interp-start-run-decision", start_run_decision), ("interp-report-before-start", report_before_start),
          ("interp-trimmed-loop-body", trimmed_loop_body), ("interp-trimmed-loop-limit", trimmed_loop_limit),
          ("interp-where-limit", where_limit), ("interp-where-rules", where_rules), ("interp-reads-bom-and-utf16", reads_bom_and_utf16),
          ("interp-pickup-keeps-clean-stop", pickup_keeps_clean_stop),
          ("interp-pickup-stop-conditions", pickup_stop_conditions),
          ("interp-main-approval-after", main_passes_approval_after)]

# The two lines of clean_stop_before_start whose conditions the plants take out one by one.
CLEAN_STOP_LINE = ('                if ("step" in entry and entry.get("on_false", "stop") == "stop" and isinstance(answer, dict)\n')
CLEAN_STATUS_LINE = '                        and not mc.goes_on(answer) and answer.get("status") in CLEAN):\n'

# One plant for each point: the text of interpreter.py that the plant replaces (once), and what it puts there.
PLANTS = [
    ("interp-plant-stop-not-to-report", "interp-stop-routes-to-report",
     "                        return after_stop_in_parts\n", "                        return nxt\n"),
    ("interp-plant-tries-on-answer", "interp-tries-not-on-answer",
     "            return step(name, body, tries=tries)\n",
     "            return [step(name, body, tries=tries) for _ in range(tries)][-1]\n"),
    ("interp-plant-now-once-per-run", "interp-now-per-step-run",
     "            now = mc.now_utc()  # once per step run (GW7)\n", '            now = s.get("_run_at")\n'),
    ("interp-plant-pickup-other-file", "interp-pickup-other-file-refused",
     "                if kept is not None and kept != sha:\n", "                if False:\n"),
    ("interp-plant-no-size-check", "interp-body-too-large",
     "            if size > max_body_bytes:\n", "            if False:\n"),
    ("interp-plant-report-last-entry", "interp-report-named-by-ledger",
     '        report_step = ledger.get("report")  # GW22a: finish_run sends this step\'s whole answer, and no report with none\n',
     '        report_step = report[-1]["id"] if report else None\n'),
    ("interp-plant-schedule-from-window", "interp-schedule-from-ledger",
     "            value = resolve(ledger[key], s, {}, None) if key in ledger else None\n",
     '            value = ((s.get(ledger["start_after"]) or {}).get("output") or {}).get(key)\n'),
    ("interp-plant-state-key-ids", "interp-state-key-ids-refused",
     '    taken = [e["id"] for e in walk_entries(doc) if e.get("id") in STATE_KEYS or str(e.get("id")).startswith("_")]\n',
     "    taken = []\n"),
    ("interp-plant-when-null-raises", "interp-when-null-skips",
     "            return not (isinstance(value, dict) and mc.goes_on(value))  # a step that was skipped answers null\n",
     "            return not mc.goes_on(value)\n"),
    ("interp-plant-approval-after-null-raises", "interp-when-null-skips",
     "            return WAIT if isinstance(after, dict) and mc.goes_on(after) else END\n",
     "            return WAIT if approval and mc.goes_on(after) else END\n"),
    ("interp-plant-start-after-go-on", "interp-start-after-continues",
     '    if start.get("on_false", "stop") != "stop" or "when" in start:\n', "    if False:\n"),
    ("interp-plant-pickup-drops-clean-stop", "interp-pickup-keeps-clean-stop",
     '            new = {"stop": clean_stop_before_start(s), "_stopped_at": None, "_pickup": False}\n',
     '            new = {"stop": None, "_stopped_at": None, "_pickup": False}\n'),
    ("interp-plant-approval-after-default", "interp-main-approval-after",
     '    after = (doc.get("approval") or {}).get("after", "approvals")\n', '    after = "approvals"\n'),
    ("interp-plant-clean-stop-after-start", "interp-pickup-stop-conditions",
     '        if not report_first or s.get("_started"):\n', "        if not report_first:\n"),
    ("interp-plant-clean-stop-tool-entry", "interp-pickup-stop-conditions", CLEAN_STOP_LINE,
     CLEAN_STOP_LINE.replace('"step" in entry and ', "")),
    ("interp-plant-clean-stop-go-on-entry", "interp-pickup-stop-conditions", CLEAN_STOP_LINE,
     CLEAN_STOP_LINE.replace('entry.get("on_false", "stop") == "stop" and ', "")),
    ("interp-plant-clean-stop-skipped-entry", "interp-pickup-stop-conditions", CLEAN_STOP_LINE,
     CLEAN_STOP_LINE.replace(" and isinstance(answer, dict)", "")),
    ("interp-plant-clean-stop-ok-step", "interp-pickup-stop-conditions", CLEAN_STATUS_LINE,
     CLEAN_STATUS_LINE.replace("and not mc.goes_on(answer) ", "")),
    ("interp-plant-clean-stop-any-status", "interp-pickup-stop-conditions", CLEAN_STATUS_LINE,
     CLEAN_STATUS_LINE.replace(' and answer.get("status") in CLEAN', "")),
    ("interp-plant-clean-stop-ok-only", "interp-pickup-stop-conditions", CLEAN_STATUS_LINE,
     CLEAN_STATUS_LINE.replace('in CLEAN', '== "ok"')),
    ("interp-plant-reads-utf8-only", "interp-reads-bom-and-utf16",
     "    doc = json.loads(check_workflow.decode(data))\n", '    doc = json.loads(data.decode("utf-8"))\n'),
    ("interp-plant-effect-in-loop-run", "interp-effect-in-loop-refused",
     '    taken = [i["id"] for e in walk_entries(doc) for i in (e.get("do") or []) if "effect" in i]\n', "    taken = []\n"),
    # (a) finish_step finished after a stop whose outcome is not in release_on
    ("interp-plant-finished-after-any-stop", "interp-effect-runs",
     "                if at is not None and not released:\n", "                if False:\n"),
    # (b) already_done runs the around entries
    ("interp-plant-already-done-runs", "interp-effect-runs",
     "                if mc.goes_on(answer):\n                    return {BEGAN + eid:",
     '                if mc.goes_on(answer) or output.get("decision") == "already_done":\n                    return {BEGAN + eid:'),
    # (c) begin_step sends take_over_stale 0 when the file leaves it out
    ("interp-plant-take-over-default-0", "interp-effect-runs",
     'take_over_stale=spec.get("take_over_stale", 1)', 'take_over_stale=spec.get("take_over_stale", 0)'),
    ("interp-plant-effect-when-ignored", "interp-effect-when-skips",
     '                if skipped(entry, s, {}):\n                    return {BEGAN + eid: {"skipped": True}',
     '                if False:\n                    return {BEGAN + eid: {"skipped": True}'),
    # The around entries of a skipped effect are skipped with it, though none has a `when` of its own.
    ("interp-plant-effect-skip-clause-removed", "interp-effect-when-skips",
     ' or (around is not None and (s.get(BEGAN + around) or {}).get("skipped")):\n', ":\n"),
    # GW35: an already_succeeded start_run is read as a refused ledger start (the run stops as a failure)
    ("interp-plant-already-succeeded-fails", "interp-start-run-decision",
     '                if a.get("status") == "ok" and o.get("decision") == "already_succeeded":\n', "                if False:\n"),
    # GW35: an already_succeeded start_run sets the stop but the run goes on to the next entry
    ("interp-plant-already-succeeded-goes-on", "interp-start-run-decision",
     '                g.add_conditional_edges(eid, lambda s, nxt=nxt: END if (s.get("stop") or {}).get("step") == START_RUN else nxt,\n',
     "                g.add_conditional_edges(eid, lambda s, nxt=nxt: nxt,\n"),
    ("interp-plant-pickup-skips-claim", "interp-effect-picked-up",
     'resume_at = {**{a: BEGIN + eid for a, eid in around_of.items()}, **{eid: BEGIN + eid for eid in effects}}',
     "resume_at = {}"),
    ("interp-plant-end-goes-to-report", "interp-end-skips-report",
     "                            return FINISH_RUN  # GW34: an `end` stop skips the report part\n",
     "                            return after_stop_in_parts\n"),
    # GW37: the key is not read, so a stop before start_run never runs the report
    ("interp-plant-report-before-start-ignored", "interp-report-before-start",
     '        report_first = ledger.get("report_before_start") is True and bool(report)\n', "        report_first = False\n"),
    # GW37: the report runs for a never-started run whether the key is true or not
    ("interp-plant-report-before-start-default-on", "interp-report-before-start",
     '        report_first = ledger.get("report_before_start") is True and bool(report)\n', "        report_first = bool(report)\n"),
    # GW37: an `end` stop before start_run runs the report too
    ("interp-plant-end-runs-report-before-start", "interp-report-before-start",
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:\n',
     '                            if report_first and (s.get("stop") or {}).get("status") in CLEAN:\n'),
    # GW37a: a stop that is not clean before start_run runs the report too
    ("interp-plant-failure-before-start-runs-report", "interp-report-before-start",
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:\n',
     "                            if report_first and not ends_run(s):\n"),
    # GW37b: the clean set is ok only, so an empty stop before start_run ends with no report
    ("interp-plant-clean-set-ok-only", "interp-report-before-start",
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:\n',
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") == "ok":\n'),
    # GW37b: any status but error runs the report, so an unavailable or precondition stop runs it
    ("interp-plant-unavailable-runs-report", "interp-report-before-start",
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:\n',
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") != "error":\n'),
    # GW37: a stop at start_after itself does not run the report
    ("interp-plant-report-before-start-not-at-start-after", "interp-report-before-start",
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:\n',
     '                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN and eid != ledger["start_after"]:\n'),
    # GW37: the last report entry of a run that never started goes on to finish_run
    ("interp-plant-unstarted-report-finishes", "interp-report-before-start",
     '                if nxt == FINISH_RUN and report_first and not s.get("_started"):\n', "                if False:\n"),
    # GW37: a run that never started ends at its first report entry, so a second entry never runs
    ("interp-plant-unstarted-ends-at-first-report-entry", "interp-report-before-start",
     '                if nxt == FINISH_RUN and report_first and not s.get("_started"):\n',
     '                if report_first and not s.get("_started") and section[eid] == "report":\n'),
    # GW37: a key true with an empty report sends finish_run for a run that never started
    ("interp-plant-empty-report-finishes", "interp-report-before-start",
     '        report_first = ledger.get("report_before_start") is True and bool(report)\n',
     '        report_first = ledger.get("report_before_start") is True\n'),
    # GW37: a stop in report of a run that never started goes to finish_run
    ("interp-plant-unstarted-report-stop-finishes", "interp-report-before-start",
     '                        return never_started_ends(s) if report_first and not s.get("_started") else FINISH_RUN\n',
     "                        return FINISH_RUN\n"),
    # GW37: a stop in report of a run that started skips finish_run (the ledger run stays started)
    ("interp-plant-started-report-stop-skips-finish", "interp-report-before-start",
     '                        return never_started_ends(s) if report_first and not s.get("_started") else FINISH_RUN\n',
     "                        return never_started_ends(s) if report_first else FINISH_RUN\n"),
    # GW37: a failure before start_run exits 0
    ("interp-plant-unstarted-failure-exits-0", "interp-report-before-start",
     "            return STOPPED if stop is not None and stop.get(\"status\") not in CLEAN else END\n", "            return END\n"),
    # GW37: a clean stop before start_run exits 1
    ("interp-plant-unstarted-clean-exits-1", "interp-report-before-start",
     "            return STOPPED if stop is not None and stop.get(\"status\") not in CLEAN else END\n", "            return STOPPED\n"),
    ("interp-plant-later-stop-replaces", "interp-first-failure-kept",
     '            return this if kept is None or (kept.get("status") in CLEAN and this["status"] not in CLEAN) else kept\n',
     "            return this\n"),
    ("interp-plant-router-reads-run-stop", "interp-first-failure-kept",
     '                if s.get("_stopped_at") == eid:\n', '                if (s.get("stop") or {}).get("step") == eid:\n'),
    # #123 C83.3: a begin_step stop that replaces an earlier failure, and a pick-up that knows the around entries but not the claim
    ("interp-plant-begin-stop-replaces", "interp-first-failure-kept",
     '"_stopped_at": BEGIN + eid, "stop": first_stop(s, this)}', '"_stopped_at": BEGIN + eid, "stop": this}'),
    ("interp-plant-pickup-at-effect-id-lost", "interp-effect-picked-up",
     'resume_at = {**{a: BEGIN + eid for a, eid in around_of.items()}, **{eid: BEGIN + eid for eid in effects}}',
     "resume_at = {a: BEGIN + eid for a, eid in around_of.items()}"),
    ("interp-plant-stop-line-no-cause", "interp-stopped-line-says-why",
     "                                     f\"{mc.step_stop_line(s.get(stop.get('step')))}\")\n",
     "                                     \"\")\n"),
    ("interp-plant-finish-refusal-drops-stop", "interp-finish-refused-after-stop",
     "                raise mc.StepStopped(refused + why)\n", "                raise mc.StepStopped(refused)\n"),
    # #276: the trimmed form gives the whole records, no keep and no drop
    ("interp-plant-trim-gives-whole-records", "interp-trimmed-loop-body",
     'project_records.project(records, value.get("keep"), value.get("drop"), where)', "records"),
    # #276: the drop paths are not read
    ("interp-plant-trim-ignores-drop", "interp-trimmed-loop-body",
     'project_records.project(records, value.get("keep"), value.get("drop"), where)',
     'project_records.project(records, value.get("keep"), None, where)'),
    # #276: an unresolved path keeps its key, with null
    ("interp-plant-trim-unresolved-null", "interp-trimmed-loop-body",
     "                    if records is not MISSING:\n                        body[key] = project_records",
     "                    if True:\n                        body[key] = None if records is MISSING else project_records"),
    ("interp-plant-trim-limit-whole-records", "interp-trimmed-loop-limit",
     'project_records.project(records, value.get("keep"), value.get("drop"), where)', "records"),
    # #276: the where is not read, so the filter keeps every record
    ("interp-plant-where-keeps-every-record", "interp-where-limit",
     'value.get("drop"), where)', 'value.get("drop"), None)'),
    ("interp-plant-where-ignored", "interp-where-rules",
     'value.get("drop"), where)', 'value.get("drop"), None)'),
    # #276: an `equals` that does not resolve keeps every record, where it must keep none
    # #276: a where beside keep is not read (a trimmed form with keep sends every server all the records)
    ("interp-plant-where-dropped-with-keep", "interp-where-rules",
     '                    where = value.get("where")\n', '                    where = None if value.get("keep") else value.get("where")\n'),
    ("interp-plant-where-unresolved-keeps-all", "interp-where-rules",
     'where = (where["field"].split("."), None if equals is MISSING else equals)',
     'where = None if equals is MISSING else (where["field"].split("."), equals)'),
]


def planted(old, new):
    """A copy of interpreter.py with `old` replaced by `new`, as a module; None when `old` is not there exactly once."""
    path = ENGINE / "interpreter.py"
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        return None
    module = types.ModuleType("interpreter_planted")
    module.__file__ = str(path)
    exec(compile(text.replace(old, new), str(path), "exec"), module.__dict__)
    return module


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}"[:1500], flush=True)
    return ok


def main():
    ok = True
    points = dict(POINTS)
    for name, point in POINTS:
        try:
            good, detail = point(interpreter)
        except Exception as e:  # noqa: BLE001 - a point that raises fails, with the error's name
            good, detail = False, f"raised {type(e).__name__}: {e}"
        ok &= flag(name, good, detail)
    for name, point_name, old, new in PLANTS:
        module = planted(old, new)
        if module is None:
            ok &= flag(name, False, "the plant's text is not in interpreter.py exactly once")
            continue
        try:
            good, detail = points[point_name](module)
        except Exception as e:  # noqa: BLE001
            good, detail = False, f"raised {type(e).__name__}: {e}"
        ok &= flag(name, not good, f"{point_name} under the plant: {'passed' if good else 'failed'} ({detail})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
