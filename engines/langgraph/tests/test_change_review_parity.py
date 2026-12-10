"""Parity of the LangGraph change review (engines/langgraph/change_review.py, #147 part 7) with the reference driver, case by case.

For each of the 20 cases of engines/change-review/tests/parity.json (the 19 of flow_driver.CASES and the second run of the night after a
first one, flow_driver.second_run_setup), flow_driver.play runs the case with flow_driver.run_flow replaced by one run of the graph:
the case's environment of the driver (a fresh replay of the change night, the runner config, the steps), the driver's LedgerStub and
its normalized row. The graph runs over a test runner that does what run_flow's `step` and `local_step` do: step_runner.run_step for
the runner steps (with the case's body edit), the claim step and the note step in this process over the stub, and the ledger step
(morning-check-run-ledger) to the stub, whose calls and answers are the row's `ledger`, never its `calls`. Each graph run keeps its
checkpoints in a SQLite file under the case's temporary folder, opened with the checkpoint file guards of morning_check.py.

The row is compared with the case's row of the committed fixture: `calls` (step, body, answer and continue, in order), `notes`,
`run_report`, `ledger` (calls and answers), `outcome`, `run_status` and `run_key`, made compact as the fixture is.

The one allowed difference is the engine word: the fixture is n8n's (its `engine`), so its run key starts `n8n:` and its run window
body has no `engine` (n8n is the default of cr_run_window.py), while the graph sends engine langgraph and its run key starts
`langgraph:`. `with_engine` is the one place that normalizes it, on both sides, to the fixture's engine: the prefix of each run key
(the run's, and the first run's of the second-run case, plain and percent-encoded as the file names of the notes and the run
report hold it) and the `engine` of the run window body. It runs before the row is made
compact, because the notes and the run report hold the run key inside their digests.

Beside the parity, one rule that the row cannot show, because `calls` and `ledger` are two lists: the order of the ledger calls
among the steps. start_run comes before the first claim and finish_run comes after the run report, the last step of the run.

Two shapes that no case of the fixture has run through the driver itself: one night through flow_driver.play with the driver's own
run_flow and once through the graph, each on a fresh ledger, and the two whole rows compared as above, the driver's row in the place of
the fixture's (CROSS): a set whose claim answers held (a ledger stub in which another run holds the set's effect key, so begin_step
answers in_progress), and a run report that lists a skipped row (beside the change, a server_config row whose value in use did not
change). Each checks first that the driver's row has its shape, so a set-up that misses the shape fails.

It prints one FLAG line for each case and each order check and exits 1 if one fails.
"""
import copy
import json
import os
import re
import sys
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGGRAPH = HERE.parent
ROOT = LANGGRAPH.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "change-review" / "tests"))
import flow_driver as d  # noqa: E402
sys.path.insert(0, str(LANGGRAPH))
import change_review as graph_flow  # noqa: E402

mc = graph_flow.mc
mock = d.mock
FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-already-reviewed"
LOCAL_STEPS = ("change-review-claim", "change-review-write-note")
# A run key of any engine, plain or percent-encoded as the two write steps put it in a file name: the run's own (its execution id is
# normalized by flow_driver.normalized) and the first run's of the second-run case.
RUN_KEY_ENGINE = re.compile(r"\b(?:n8n|windmill|langgraph)(:|%3A)(?=<execution_id>|setuprun\b)")
ORDERS = []


def with_engine(value, engine):
    """The one allowed difference, normalized in one place: every run key prefix becomes `engine`, and the run window body carries
    `engine` only when it is not n8n, the default that the driver leaves out."""
    def walk(item):
        if isinstance(item, dict):
            item = {walk(k): walk(v) for k, v in item.items()}
            if item.get("step") == "change-review-run-window" and isinstance(item.get("body"), dict):
                body = {k: v for k, v in item["body"].items() if k != "engine"}
                item["body"] = body if engine == "n8n" else {**body, "engine": engine}
            return item
        if isinstance(item, list):
            return [walk(v) for v in item]
        if isinstance(item, str):
            return RUN_KEY_ENGINE.sub(lambda m: engine + m.group(1), item)
        return item
    return walk(value)


def noted_change_key():
    """The change_key of the set of the change night: the body of the claim in the fixture's noted case."""
    return next(c["body"]["change_key"] for c in FIXTURE["cases"]["noted"]["calls"] if c["step"] == "change-review-claim")


def held_ledger():
    """A ledger stub in which another run holds the claim of the night's set: begin_step answers in_progress for its effect key, so
    the claim step answers held."""
    ledger = d.LedgerStub()
    ledger.steps[d.cr_ledger.effect_key(noted_change_key())] = {
        "status": "started", "run_key": "n8n:anotherrun", "attempts": 1, "began": ledger.now,
        "stale_after": d.cr.load_config()["effect_stale_after_seconds"]}
    return ledger


def with_a_skipped_row(night_dir):
    """Beside the change, at its time, a server_config row whose value in use did not change: change-candidates skips it, so the run
    report lists it under `skipped`. The night has no change.json, whose agreement checks allow one change only."""
    d.without_marker(night_dir)

    def change(doc):
        server = doc["lab-f"]
        server["changes"].append({**server["changes"][0], "configuration_name": "max degree of parallelism",
                                  "old_value_configured": 8, "new_value_configured": 4, "old_value_in_use": 8, "new_value_in_use": 8,
                                  "change_description": "max degree of parallelism changed from 8 to 4"})
        server["change_count"] = len(server["changes"])
    d.edit_json(night_dir / "get_server_config_changes.json", change)


# (name, case, a fresh ledger, the shape that the driver's row must have)
CROSS = [
    ("held-claim", d.CASES[0], held_ledger, lambda row: row["outcome"] == "held"),
    ("skipped-row", d.Case("skipped-row", mutate=with_a_skipped_row), d.LedgerStub,
     lambda row: "value_in_use did not change" in json.dumps(row["run_report"])),
]


def local_step(env, ledger, name, body):
    """The claim step and the note step in this process over the recording stub, wrapped as the runner wraps an answer (the
    driver's local_step)."""
    dies = name == "change-review-write-note" and env["kind"] == "note-dies"
    body = json.loads(json.dumps(body))
    with mock.patch.object(d.ledger_step, "sqlcmd_call", d.stub_in_place_of_sqlcmd(ledger, dies)):
        try:
            module = d.cr_claim if name == "change-review-claim" else d.cr_write_note
            out = module.run(body, d.cr.load_config(), note_dir=os.environ["CR_NOTE_DIR"], settings={})
        except d.StepDied:
            return {"output": None, "continue": False, "exit_code": 9}
    return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}


def run_graph(env, ledger, execution_id, plants=(), engine=None):
    """flow_driver.run_flow's place: one run of the graph. `plants` and `engine` are the driver's own and are not read: the graph
    has no plants and its engine is langgraph."""
    calls, order = [], []

    def step(name, body, tries=1):
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = edit[1](copy.deepcopy(body))
        if name == graph_flow.LEDGER_STEP:
            order.append((body.get("call"), len(calls)))
            try:
                answer = ledger.call(body)
            except d.LedgerError as e:
                return {"output": {"status": "error", "continue": False, "messages": [str(e)]}, "continue": False, "exit_code": 1}
            return {"output": answer, "continue": True, "exit_code": 0}
        if name in LOCAL_STEPS:
            doc = local_step(env, ledger, name, body)
        else:
            http_status, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                      config_path=env["runner_config"])
            if http_status != 200:
                raise RuntimeError(f"step {name} gave {http_status}: {doc.get('error')}")
        calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
        return doc

    def lite(tool, arguments):
        answer = d.lite_call(env, tool, arguments)
        calls.append({"step": f"lite:{tool}", "body": copy.deepcopy(arguments), "answer": answer, "continue": None})
        return answer

    conn = mc.checkpoint_file(str(Path(env["tmp"]) / f"checkpoints-{execution_id}.sqlite"), "run")
    with closing(conn):
        graph = graph_flow.build_graph(step, lite, execution_id).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = graph_flow.run_config(execution_id)
        graph.invoke({"request": {"window_end": d.lite_replay_as_of()}}, config, durability="sync")
        end = graph_flow.run_end(graph.get_state(config).values)
    ORDERS.append({"order": order, "calls": [c["step"] for c in calls]})
    return {"calls": calls, **end}


def first_difference(want, got, path="row"):
    """The path of the first difference of two values and both sides, or None."""
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got or k not in want:
                return f"{path}.{k}: only in the {'fixture' if k in want else 'graph'}"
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
            return f"{path}: {len(want)} items in the fixture, {len(got)} from the graph"
        return None
    if want != got:
        return f"{path}: fixture {json.dumps(want)[:160]} graph {json.dumps(got)[:160]}"
    return None


def order_problem(seen):
    """What is wrong with the place of the ledger calls among the steps, or None."""
    names = [c for c, _ in seen["order"]]
    if names.count("start_run") > 1 or names.count("finish_run") > 1:
        return f"ledger calls {names}"
    steps = seen["calls"]
    for call, before in seen["order"]:
        if call == "start_run" and "change-review-claim" in steps[:before]:
            return f"start_run after a claim (after {before} steps)"
        if call == "finish_run" and (before != len(steps) or steps[-1:] != ["change-review-write-run-report"]):
            return f"finish_run after {before} of {len(steps)} steps, not after the run report"
    return None


def main():
    engine = FIXTURE["engine"]
    want = FIXTURE["cases"]
    cases = [(c.name, c, {}) for c in d.CASES] + [(SECOND_RUN, d.CASES[0], {"after": d.second_run_setup})]
    failed = 0
    names = sorted(n for n, _, _ in cases)
    good = names == sorted(want) and len(names) == 20
    failed += not good
    print(f"FLAG cases {'PASS' if good else 'FAIL'}: {len(names)} cases, fixture {len(want)}")
    with mock.patch.object(d, "run_flow", run_graph):
        for name, case, options in cases:
            del ORDERS[:]
            try:
                row = d.play(case, **options)
                problem = first_difference(with_engine(want.get(name), engine), d.compact(with_engine(row, engine)))
            except Exception as e:  # a crash of one case is its FAIL line, and the next case still runs
                problem = f"raised {type(e).__name__}: {str(e)[:300]}"
            failed += bool(problem)
            print(f"FLAG case {name} {'PASS' if not problem else 'FAIL'}: {problem or 'equal to the fixture'}")
            problem = order_problem(ORDERS[-1]) if ORDERS else "the graph did not run"
            failed += bool(problem)
            print(f"FLAG order {name} {'PASS' if not problem else 'FAIL'}: {problem or 'start_run before the first claim, finish_run last'}")
    for name, case, ledger_of, shape in CROSS:
        del ORDERS[:]
        try:
            want_row = d.play(case, ledger=ledger_of())
            if not shape(want_row):
                problem = f"the driver's row has not the shape of the case: outcome {want_row['outcome']}"
            else:
                with mock.patch.object(d, "run_flow", run_graph):
                    row = d.play(case, ledger=ledger_of())
                problem = first_difference(d.compact(with_engine(want_row, engine)), d.compact(with_engine(row, engine)))
        except Exception as e:
            problem = f"raised {type(e).__name__}: {str(e)[:300]}"
        failed += bool(problem)
        print(f"FLAG driver {name} {'PASS' if not problem else 'FAIL'}: {problem or 'the graph equal to the driver'}")
        problem = order_problem(ORDERS[-1]) if ORDERS else "the graph did not run"
        failed += bool(problem)
        print(f"FLAG order {name} {'PASS' if not problem else 'FAIL'}: {problem or 'start_run before the first claim, finish_run last'}")
    print(f"FLAG summary {'PASS' if not failed else 'FAIL'}: {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
