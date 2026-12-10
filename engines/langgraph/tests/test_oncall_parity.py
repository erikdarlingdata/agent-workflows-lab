"""The parity test of the LangGraph on-call graph, engines/langgraph/oncall.py (#126 part 7), case by case.

    python engines/langgraph/tests/test_oncall_parity.py [--case <name>] [--plants | --plant <name>]

Each of the 7 cases of engines/oncall/tests/parity.json runs through the environment of the reference driver
(engines/oncall/tests/flow_driver.py, imported, never copied: a fresh replay of lab-incident-1, the recorded model, the real steps
through step_runner.run_step) with one run of the graph in place of the driver's run_flow. The test's runner does for each step
what the driver does (the model answer of the case is written before investigation-step, another agent claims between the pick
and the claim in already-claimed), and sends the run-ledger step to the driver's LedgerStub, so the ledger calls are recorded
under `ledger` and never under `calls`. The whole row is compared: the calls with step, body, answer and continue in order, the
file the submit wrote, the local .md and .json, the ledger calls and answers, the outcome, the run status and the run key.

The one allowed difference is the engine prefix of the run key: `langgraph:` here and `step-runner:` in the fixture (the amended R2
on #126). engine_neutral() is the one place that normalizes it, on both sides, file names included. Like the n8n wiring test, the
window answer of a run is recorded with the collection logs that the graph sent to morning-check-lite-to-gate, because the driver
fills them into the dict that it recorded as that answer.

The shapes that no case of the fixture has (a begin_step that answers in_progress or already_done or fails, a submit that declines
or dies) are cases that run the same night through the driver's own run and through the graph and compare the two whole rows: the
driver is the reference there, and parity.json is not changed. Each run also gets an order check of the ledger calls against the
steps: start_run after the claim, begin_step after the local report and before the submit, finish_step after it, finish_run last.

PLANTS are defects of the graph, each a text change of oncall.py that is run in place of the module; the named case must fail.
Every check prints `FLAG <name> PASS|FAIL` (no colon in a name: tools/ci_select.py counts those lines), and the test exits 1
on any FAIL.
"""
import copy
import json
import re
import sys
import traceback
import types
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGGRAPH = HERE.parent
ROOT = LANGGRAPH.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver as d  # noqa: E402
sys.path.insert(0, str(LANGGRAPH))
import morning_check as mc  # noqa: E402
import oncall as graph_flow  # noqa: E402

FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-no-open-request"
REQUEST_ID = json.loads((d.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
RUN_KEY_ENGINE = re.compile(r"\b(?:langgraph|step-runner)(?::|%3A)(?=<execution_id>|setup-run\b)")


def engine_neutral(value):
    """The one place that normalizes the engine prefix of the run key (langgraph: of the graph, step-runner: of the fixture and the
    driver) to `<engine>:`, in every string of the row, file names included. A run key with no prefix keeps none, so it differs."""
    return json.loads(RUN_KEY_ENGINE.sub("<engine>:", json.dumps(value)))


def ledger_answer(ledger, body):
    """The run-ledger step's answer over the driver's LedgerStub: its answer as the output, or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    return {"status": answer.get("status"), "continue": answer.get("status") == "ok", "output": answer, "exit_code": 0}


def run_graph(env, ledger, execution_id, module, seen):
    """flow_driver.run_flow's place: one run of the graph `module` (oncall, or a planted copy). `seen` gets the order of the run:
    each step and each ledger call by name, in the order they were made."""
    calls, order = [], []

    def step(name, body, tries=1):
        if name == module.LEDGER_STEP:
            order.append("ledger:" + str(body.get("call")))
            return ledger_answer(ledger, copy.deepcopy(body))
        if name == "investigation-step":
            finding = body["finding"]
            model = env["case"].model or d.model_text(67300)
            env["models"].mkdir(parents=True, exist_ok=True)
            (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
        http_status, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                  config_path=env["step_configs"].get(name, env["runner_config"]))
        if http_status != 200:
            raise RuntimeError(f"step {name} gave {http_status}: {doc.get('error')}")
        calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
        order.append(name)
        if name == "investigation-request-pick" and env["case"].preclaim and (doc["output"] or {}).get("continue"):
            # another agent takes the request between the pick and the claim (the case of the fixture, made by the test)
            d.lite_call(env, d.oc.CLAIM_TOOL, {"request_id": doc["output"]["request"]["request_id"], "agent_id": "another-agent"})
        return doc

    def lite(tool, arguments):
        answer = d.lite_call(env, tool, arguments)
        calls.append({"step": "lite:" + tool, "body": copy.deepcopy(arguments), "answer": answer, "continue": None})
        order.append("lite:" + tool)
        return answer

    conn = mc.checkpoint_file(str(Path(env["tmp"]) / f"checkpoints-{execution_id}.sqlite"), "run")
    with closing(conn):
        graph = module.build_graph(step, lite, execution_id).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = module.run_config(execution_id)
        graph.invoke({"started": False}, config, durability="sync")
        end = module.run_end(graph.get_state(config).values)
    windows = [c for c in calls if c["step"] == "oncall-window"]
    gates = [c for c in calls if c["step"] == "morning-check-lite-to-gate"]
    if windows and gates and windows[0]["answer"]:
        windows[0]["answer"]["entry"]["collection_logs"] = copy.deepcopy(gates[0]["body"]["collection_logs"])
    seen[:] = order
    return {"calls": calls, **end}


def play(case, module=None, graph=True, ledger=None, **options):
    """One run of the case through the driver's play(): with the graph in place of run_flow, or the driver's own run."""
    seen = []
    if not graph:
        return d.play(case, ledger=ledger, **options), seen
    module = module or graph_flow
    reference = d.run_flow
    # play() and second_run_setup() call the module's run_flow, so the graph takes its place for this run only (no unittest.mock:
    # tools/ci_select.py reads an import of unittest as a unittest file).
    d.run_flow = lambda env, led, execution_id, plants=(): run_graph(env, led, execution_id, module, seen)
    try:
        return d.play(case, ledger=ledger, **options), seen
    finally:
        d.run_flow = reference


def case_named(name):
    return next(c for c in d.CASES if c.name == name)


def fixture_run(name, module=None):
    if name == SECOND_RUN:
        return play(d.CASES[0], module, after=d.second_run_setup)
    return play(case_named(name), module)


def first_difference(want, got, path="row"):
    """The path of the first difference of two values and both sides, or None."""
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got or k not in want:
                return f"{path}.{k}: only in the {'reference' if k in want else 'graph'}"
            found = first_difference(want[k], got[k], f"{path}.{k}")
            if found:
                return found
        return None
    if isinstance(want, list) and isinstance(got, list):
        for i, (a, b) in enumerate(zip(want, got)):
            found = first_difference(a, b, f"{path}[{i}]")
            if found:
                return found
        if len(want) != len(got):
            return f"{path}: {len(want)} items in the reference, {len(got)} from the graph"
        return None
    if want != got:
        return f"{path}: reference {json.dumps(want)[:160]} graph {json.dumps(got)[:160]}"
    return None


def order_problem(seen):
    """The first ledger call out of its place among the steps, or None."""
    def at(name):
        return [i for i, n in enumerate(seen) if n == name]
    claim, start = at("oncall-claim"), at("ledger:start_run")
    write, begin, submit = at("oncall-write-report"), at("ledger:begin_step"), at("oncall-submit")
    finish_step, finish_run = at("ledger:finish_step"), at("ledger:finish_run")
    if start and (not claim or start[0] < claim[-1]):
        return "start_run before the claim"
    if begin and (not write or begin[0] < write[-1]):
        return "begin_step before the local report"
    if submit and (not write or submit[0] < write[-1]):
        return "the submit before the local report"
    if submit and (not begin or submit[0] < begin[-1]):
        return "the submit outside begin_step"
    if finish_step and (not submit or finish_step[0] < submit[-1]):
        return "finish_step before the submit"
    if finish_run and (finish_run[0] != len(seen) - 1 or len(finish_run) > 1):
        return "finish_run not last"
    return None


def preloaded(status):
    """A ledger whose effect key submit:<request_id> another run holds (started, not stale) or finished."""
    def make():
        ledger = d.LedgerStub()
        ledger.steps[f"submit:{REQUEST_ID}"] = {"status": status, "run_key": "step-runner:other-run", "attempts": 1, "began": 0.0,
                                                "stale_after": d.STALE_AFTER_SECONDS}
        return ledger
    return make


def failing(call):
    def make():
        ledger = d.LedgerStub()
        ledger.failing.add(call)
        return ledger
    return make


# The driver-against-graph cases: name -> (case, the ledger it starts from, the options of flow_driver.play).
DRIVER_CASES = {
    "driver-submit-in-progress": ("submitted-report", preloaded("started"), {}),
    "driver-already-submitted": ("submitted-report", preloaded("finished"), {}),
    "driver-begin-step-fails": ("submitted-report", failing("begin_step"), {}),
    "driver-submit-declines": ("submitted-report", d.LedgerStub, {"declined_submit": "not_served"}),
    "driver-submit-dies": ("submitted-report", d.LedgerStub, {"dying_submit": True}),
}


def check(name, module=None):
    """One case: the graph's row against the fixture's (or the driver's own run), and the order check. Returns a problem or None."""
    try:
        if name in DRIVER_CASES:
            case, ledger, options = DRIVER_CASES[name]
            want, _ = play(case_named(case), graph=False, ledger=ledger(), **options)
            got, seen = play(case_named(case), module, ledger=ledger(), **options)
        else:
            want = FIXTURE["cases"][name]
            got, seen = fixture_run(name, module)
    except Exception as e:  # a planted graph may raise; the case then fails with the error
        return f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}"
    return first_difference(engine_neutral(want), engine_neutral(got)) or order_problem(seen)


# name -> ([(text of oncall.py, its planted text), ...], the case that must fail)
PLANTS = {
    "start_run before the claim": ([('ORDER = ["pick", "claim", "start_run",', 'ORDER = ["pick", "start_run", "claim",')],
                                   "already-claimed"),
    "a refused claim goes on": ([("        if not mc.goes_on(claim_answer):\n", "        if False:\n")], "already-claimed"),
    "the submit before the local report": ([('"report", "write_report", "submit"]', '"report", "submit", "write_report"]')],
                                           "submitted-report"),
    "begin_step after the submit": ([("        began = ledger(s, effect)\n",
                                      '        early = step("oncall-submit", {"submit": s["report"]["submit"]})\n'
                                      "        began = ledger(s, effect)\n"),
                                     ('        answer = step("oncall-submit", {"submit": s["report"]["submit"]})\n',
                                      "        answer = early\n")], "submitted-report"),
    "no finish_step after a submit": ([('        finished = ledger(s, {"call": "finish_step",',
                                        '        finished = {"status": "ok"} or ledger(s, {"call": "finish_step",')],
                                      "submitted-report"),
    "finish_run before finish_step": ([('        finished = ledger(s, {"call": "finish_step",',
                                        '        ledger(s, {"call": "finish_run", "workflow_name": WORKFLOW, "run_status": "succeeded"})\n'
                                        '        finished = ledger(s, {"call": "finish_step",')], "submitted-report"),
    "a clean stop ends failed": ([('    return {"run_status": oc.ledger_end(o.get("status"), o.get("outcome")),',
                                   '    return {"run_status": "failed" if o.get("continue") is False and o.get("status") in ("ok", "empty")'
                                   ' else oc.ledger_end(o.get("status"), o.get("outcome")),')], "driver-submit-in-progress"),
    "already_submitted ends failed": ([('            return stopped({"status": "ok", "continue": False, "outcome": "already_submitted"})',
                                        '            return {"end": {"run_status": "failed", "outcome": "already_submitted"}}')],
                                      "driver-already-submitted"),
    "a node branches on verdict": ([('        r = s["report"]\n',
                                     '        r = s["report"]\n        if r["submit"].get("verdict") == "needs_person":\n'
                                     '            return stopped({"status": "ok", "continue": False, "outcome": "no_request"})\n')],
                                   "collector-gap"),
    "investigation-report without tool_data": ([('        return {"investigation": inv, "number_check": number_check}',
                                                 '        return {"investigation": {k: v for k, v in inv.items() if k != "tool_data"}'
                                                 ' if inv else inv, "number_check": number_check}')], "submitted-report"),
    "investigation-report without number_check_input": ([('        return {"investigation": inv, "number_check": number_check}',
                                                          '        return {"investigation": {k: v for k, v in inv.items()'
                                                          ' if k != "number_check_input"} if inv else inv, "number_check": number_check}')],
                                                        "submitted-report"),
    "the bare execution id as run key": ([('    run_key = f"{ENGINE}:{thread_id}"', "    run_key = thread_id")], "submitted-report"),
    "the gate is not read": ([('        if (s.get("gate") or {}).get("continue") is True:', "        if True:")], "collector-gap"),
    "a stop before the claim sends finish_run": ([('        if not s.get("started"):', "        if False:")], SECOND_RUN),
    "a failed begin_step goes on": ([("        if began is None:\n", '        if began is None:\n'
                                      '            began = {"decision": "go", "attempts": 1}\n        if False:\n')],
                                    "driver-begin-step-fails"),
    "a declined submit keeps the key": ([('        elif (submitted or {}).get("outcome") in FREED_AFTER:', "        elif False:")],
                                        "driver-submit-declines"),
    "a dead submit frees the key": ([('        elif (submitted or {}).get("outcome") in FREED_AFTER:', "        elif True:")],
                                    "driver-submit-dies"),
}


def planted(name):
    """A copy of the oncall module with the plant's text changes, each of which must match once."""
    path = LANGGRAPH / "oncall.py"
    text = path.read_text(encoding="utf-8")
    for old, new in PLANTS[name][0]:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times in oncall.py")
        text = text.replace(old, new)
    module = types.ModuleType("oncall_planted")
    module.__file__ = str(path)
    exec(compile(text, str(path), "exec"), module.__dict__)
    return module


def main(argv):
    names = list(FIXTURE["cases"]) + list(DRIVER_CASES)
    flags = []
    if "--case" in argv:
        names = [argv[argv.index("--case") + 1]]
    if "--plants" in argv or "--plant" in argv:
        plants = [argv[argv.index("--plant") + 1]] if "--plant" in argv else list(PLANTS)
        for name in plants:
            problem = check(PLANTS[name][1], planted(name))
            flags.append((f"plant {name}", problem is not None, f"{PLANTS[name][1]}, {problem}"))
    else:
        if sorted(FIXTURE["cases"]) != sorted([c.name for c in d.CASES] + [SECOND_RUN]):
            flags.append(("fixture cases", False, f"the fixture has {sorted(FIXTURE['cases'])}"))
        for name in names:
            problem = check(name)
            flags.append((f"case {name}", problem is None, problem or ""))
    for name, ok, detail in flags:
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}" + (f" ({detail[:400]})" if detail else ""))
    failed = sum(1 for _, ok, _ in flags if not ok)
    print(f"TOTAL oncall parity: {len(flags) - failed} PASS, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
