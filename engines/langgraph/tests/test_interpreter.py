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
- interp-plant-*: a plant for each point, a copy of interpreter.py with that rule broken, which the point must catch.
"""

import json
import sqlite3
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
sys.path.insert(0, str(ENGINE))

import interpreter  # noqa: E402
import morning_check as mc  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402

# The runner's answer shape (top_level of step_runner.py), which mc.goes_on reads: exit code 0 and an output object
# with a status word and continue true.
OK = {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
ERROR = {"status": "error", "continue": False, "error": "planted"}
LEDGER = "run-ledger"


def doc_of(parts, report):
    return {"schema": 1, "workflow": "morning-check", "trigger": {"manual": True}, "parts": parts, "report": report,
            "ledger": {"step": LEDGER, "start_after": "w", "run_key": "w.output.key"}}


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
    doc = doc_of([step_entry("w"), step_entry("big", **{"in": {"text": {"value": "x" * 200}}, "on_false": "go_on"})],
                 [step_entry("r", **{"in": {"big": "big"}})])
    steps = Steps()
    graph, config, _ = run(module, doc, steps, max_body_bytes=100)
    big = (graph.get_state(config).values or {}).get("big") or {}
    stop = module.stop_of("big", big)
    ok = "step-big" not in steps.names() and stop == {"step": "big", "status": "error", "outcome": "body_too_large"}
    return ok, f"calls {steps.names()}, stop {stop}"


POINTS = [("interp-stop-routes-to-report", stop_routes_to_report), ("interp-tries-not-on-answer", tries_not_on_answer),
          ("interp-now-per-step-run", now_per_step_run), ("interp-pickup-other-file-refused", pickup_other_file_refused),
          ("interp-body-too-large", body_too_large)]

# One plant for each point: the text of interpreter.py that the plant replaces (once), and what it puts there.
PLANTS = [
    ("interp-plant-stop-not-to-report", "interp-stop-routes-to-report",
     "                        return after_stop_in_parts\n", "                        return nxt\n"),
    ("interp-plant-tries-on-answer", "interp-tries-not-on-answer",
     '            return step(entry["step"], body, tries=entry.get("tries", 1))\n',
     '            return [step(entry["step"], body, tries=entry.get("tries", 1)) for _ in range(entry.get("tries", 1))][-1]\n'),
    ("interp-plant-now-once-per-run", "interp-now-per-step-run",
     "            now = mc.now_utc()  # once per step run (GW7)\n", '            now = s.get("_run_at")\n'),
    ("interp-plant-pickup-other-file", "interp-pickup-other-file-refused",
     "                if kept is not None and kept != sha:\n", "                if False:\n"),
    ("interp-plant-no-size-check", "interp-body-too-large",
     "            if size > max_body_bytes:\n", "            if False:\n"),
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
