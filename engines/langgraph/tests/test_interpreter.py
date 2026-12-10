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
- interp-start-after-continues: a ledger.start_after step with on_false go_on or a `when` is refused; the default and
  on_false stop run;
- interp-effect-refused: a file with an `effect` (the checker's own path-effect.json) is refused (GW11 is not run here);
- interp-first-failure-kept: of two stops in one run, finish_run gets the first failure, else the first clean stop (GW23), a
  stop in report goes to finish_run, and the pick-up runs the failed step again and then the rest of the run;
- interp-stopped-line-says-why: the stopped line of a failure ends with mc.step_stop_line of the step's answer;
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
    return verdicts(module, refuse, accept, lambda n: f"a state key of the interpreter: {n}")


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
    return verdicts(module, refuse, accept, lambda n: "ledger.start_after w")


def effect_refused(module):
    refuse = [("note", {"path": ROOT / "components" / "workflow-spec" / "tests" / "valid" / "path-effect.json"})]
    accept = [("morning-check.json", {"path": ROOT / "workflows" / "morning-check.json"})]
    return verdicts(module, refuse, accept, lambda n: f"{n} has an effect")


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
    return not bad, f"wrong: {bad[:2]}"


def stopped_line_says_why(module):
    _, _, stopped = run(module, doc_of([step_entry("w"), step_entry("x")], [step_entry("r")]), Steps({"step-x": ERROR}))
    return stopped is not None and stopped.startswith("Stopped at x: ") and stopped.endswith(": planted"), f"stopped {stopped}"


POINTS = [("interp-stop-routes-to-report", stop_routes_to_report), ("interp-tries-not-on-answer", tries_not_on_answer),
          ("interp-now-per-step-run", now_per_step_run), ("interp-pickup-other-file-refused", pickup_other_file_refused),
          ("interp-body-too-large", body_too_large), ("interp-report-named-by-ledger", report_named_by_ledger),
          ("interp-schedule-from-ledger", schedule_from_ledger),
          ("interp-state-key-ids-refused", state_key_ids_refused), ("interp-when-null-skips", when_null_skips),
          ("interp-start-after-continues", start_after_continues), ("interp-effect-refused", effect_refused),
          ("interp-first-failure-kept", first_failure_kept), ("interp-stopped-line-says-why", stopped_line_says_why)]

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
    ("interp-plant-effect-run", "interp-effect-refused",
     '    taken = [e["id"] for e in walk_entries(doc) if "effect" in e]\n', "    taken = []\n"),
    ("interp-plant-later-stop-replaces", "interp-first-failure-kept",
     '                    if kept is None or (kept.get("status") in CLEAN and this["status"] not in CLEAN):\n',
     "                    if True:\n"),
    ("interp-plant-router-reads-run-stop", "interp-first-failure-kept",
     '                if s.get("_stopped_at") == eid:\n', '                if (s.get("stop") or {}).get("step") == eid:\n'),
    ("interp-plant-stop-line-no-cause", "interp-stopped-line-says-why",
     "                                     f\"{mc.step_stop_line(s.get(stop.get('step')))}\")\n",
     "                                     \"\")\n"),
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
