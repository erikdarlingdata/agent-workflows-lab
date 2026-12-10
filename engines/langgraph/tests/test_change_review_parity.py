"""Parity of the LangGraph change review (engines/langgraph/change_review.py, #147 part 7) with the reference driver, case by case.

For each of the 30 cases of engines/change-review/tests/parity.json (the 29 of flow_driver.CASES and the second run of the night after a
first one, flow_driver.second_run_setup), flow_driver.play runs the case with flow_driver.run_flow replaced by one run of the graph:
the case's environment of the driver (a fresh replay of the change night, the runner config, the steps), the driver's LedgerStub and
its normalized row. The graph runs over a test runner that does what run_flow's `step` and `local_step` do: step_runner.run_step for
the runner steps (with the case's body edit), the claim step and the note step in this process over the stub, and the ledger step
(morning-check-run-ledger) to the stub, whose calls and answers are the row's `ledger`, never its `calls`. Each graph run keeps its
checkpoints in a SQLite file under the case's temporary folder, opened with the checkpoint file guards of morning_check.py.

The row is compared with the case's row of the committed fixture: `calls` (step, body, answer and continue, in order), `notes`,
`run_report`, `ledger` (calls and answers), `outcome`, `run_status` and `run_key`, made compact as the fixture is.

The allowed differences are two. The engine word: the fixture is n8n's (its `engine`), so its run key starts `n8n:` and its run window
body has no `engine` (n8n is the default of cr_run_window.py), while the graph sends engine langgraph and its run key starts
`langgraph:`. And the `trigger` of the run window body (CR5 on #147): the driver sends none, and the graph sends webhook for a request
that has none, as the cases' requests have none, so started_by (manual) and scheduled_for (null) of the run window answer stay those of
the rows. `with_engine` is the one place that normalizes both, on both sides: the prefix of each run key becomes the fixture's engine
(the run's, and the first run's of the second-run case, plain and percent-encoded as the file names of the notes and the run report
hold it), the `engine` of the run window body is the fixture's, and its `trigger` is left out. It runs before the row is made compact,
because the notes and the run report hold the run key inside their digests.

Beside the parity, one rule that the row cannot show, because `calls` and `ledger` are two lists: the order of the ledger calls
among the steps. start_run comes before the first claim and finish_run comes after the run report, the last step of the run.

Nine shapes that no case of the fixture has run through the driver itself: one night through flow_driver.play with the driver's own
run_flow and once through the graph, each on a fresh ledger, and the two whole rows compared as above, the driver's row in the place of
the fixture's (CROSS): a set whose claim answers held (a ledger stub in which another run holds the set's effect key, so begin_step
answers in_progress), and a run report that lists a skipped row (beside the change, a server_config row whose value in use did not
change), and beside them a server list that failed whose start_run the ledger refuses (no run report and no finish_run, CR2c). The
ledger paths of the noted night, each on the ledger stub of its scenario in engines/change-review/tests/test_change_review_flow.py: a
run window whose body is edited to bad_input (the run ends with no ledger call), a run that already succeeded (`runs` seeded under
both engine prefixes, so start_run answers already_succeeded for either run key), start_run refused at the server (`failing`),
begin_step refused, finish_step refused, and finish_run answered with an error (`answering`). Each checks first that the driver's row
has its shape, so a set-up that misses the shape fails.

The schedule path (CR5), which the driver has not: the noted night through the graph with trigger schedule in the request, as the
outside scheduler writes it. The run window answers started_by schedule and scheduled_for the start of the hour of the run's clock,
and start_run sends started_by schedule and that scheduled_for. It also checks the engine word that with_engine normalizes away: the
graph's run key starts `langgraph:`.

The attempts of each set in the checkpoint (CR7): the noted night through the graph, and the `sets` of the graph's final state hold
the attempts that the claim answered, which the note step got.

The checkpoint file (#271): change_review.main refuses a --checkpoints path that resolves inside the repository, as morning_check.main
does (one rule, morning_check.inside_repo): a plain path, ones that come back in through `..`, one through `~` with HOME and
USERPROFILE set to a folder of the repository, and one through a symlink outside it (skipped with a SKIP line where no link can be
made) each print one stopped line, exit 1 and make no file. A plant of change_review.py that drops the call must fail the same check.

It prints one FLAG line for each case and each order check and exits 1 if one fails.
"""
import copy
import io
import json
import os
import re
import sys
import tempfile
import types
import uuid
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGGRAPH = HERE.parent
ROOT = LANGGRAPH.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "change-review" / "tests"))
import flow_driver_hand as d  # noqa: E402  (the frozen driver of the hand wiring, beside parity-hand.json)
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
    """The allowed differences, normalized in one place: every run key prefix becomes `engine`, the run window body carries
    `engine` only when it is not n8n, the default that the driver leaves out, and its `trigger` is left out (CR5)."""
    def walk(item):
        if isinstance(item, dict):
            item = {walk(k): walk(v) for k, v in item.items()}
            if item.get("step") == "change-review-run-window" and isinstance(item.get("body"), dict):
                body = {k: v for k, v in item["body"].items() if k not in ("engine", "trigger")}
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


def refusing_start_run():
    """A ledger stub that is down for start_run: the call raises, so the run has no row."""
    ledger = d.LedgerStub()
    ledger.failing.add("start_run")
    return ledger


def refusing(call):
    """A ledger stub that is down for one call: the call raises."""
    def ledger_of():
        ledger = d.LedgerStub()
        ledger.failing = {call}
        return ledger
    return ledger_of


ALREADY_SUCCEEDED_RUN = "alreadysucceeded1"


def already_succeeded_ledger():
    """A ledger stub that holds the run as succeeded under both engine prefixes, so start_run answers already_succeeded."""
    ledger = d.LedgerStub()
    for engine in ("n8n", "langgraph"):
        ledger.runs[f"{engine}:{ALREADY_SUCCEEDED_RUN}"] = "succeeded"
    return ledger


def finish_run_answering_error():
    """A ledger stub that answers {status: error} for finish_run, an answer and not a raised error."""
    ledger = d.LedgerStub()
    ledger.answering = {"finish_run": {"status": "error", "message": "50022 the run has a started step"}}
    return ledger


def with_a_bad_window_end(body):
    """The run window body with a window_end that is not a time: the step answers bad_input with the same message on both sides."""
    return {**body, "window_end": "not a time"}


def ledger_calls(row):
    return [c["call"]["call"] for c in row["ledger"]]


def steps_of(row):
    return [c["step"] for c in row["calls"]]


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


# (name, case, a fresh ledger, the shape that the driver's row must have, the options of flow_driver.play)
CROSS = [
    ("held-claim", d.CASES[0], held_ledger, lambda row: row["outcome"] == "held", {}),
    ("skipped-row", d.Case("skipped-row", mutate=with_a_skipped_row), d.LedgerStub,
     lambda row: "value_in_use did not change" in json.dumps(row["run_report"]), {}),
    ("list-failed-start-refused", next(c for c in d.CASES if c.name == "server-list-failed"), refusing_start_run,
     lambda row: [c["call"]["call"] for c in row["ledger"]] == ["start_run"] and not row["run_report"], {}),
    ("run-window-bad-input", d.Case("run-window-bad-input", body_edit=("change-review-run-window", with_a_bad_window_end)), d.LedgerStub,
     lambda row: row["outcome"] == "bad_input" and not row["ledger"] and steps_of(row) == ["change-review-run-window"], {}),
    ("already-succeeded", d.CASES[0], already_succeeded_ledger,
     lambda row: (row["outcome"], row["run_status"]) == ("already_succeeded", None) and ledger_calls(row) == ["start_run"]
     and "change-review-claim" not in steps_of(row) and not row["run_report"], {"execution_id": ALREADY_SUCCEEDED_RUN}),
    ("start-run-refused-at-server", d.CASES[0], refusing("start_run"),
     lambda row: (row["outcome"], row["run_status"]) == ("ledger_failed", None) and ledger_calls(row) == ["start_run"]
     and "change-candidates" in steps_of(row) and "change-review-claim" not in steps_of(row) and not row["run_report"], {}),
    ("begin-step-refused", d.CASES[0], refusing("begin_step"),
     lambda row: (row["outcome"], row["run_status"]) == ("ledger_failed", "failed")
     and ledger_calls(row) == ["start_run", "begin_step", "finish_run"] and "change-review-write-note" not in steps_of(row), {}),
    ("finish-step-refused", d.CASES[0], refusing("finish_step"),
     lambda row: (row["outcome"], row["run_status"]) == ("ledger_failed", "failed")
     and ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], {}),
    ("finish-run-refused", d.CASES[0], finish_run_answering_error,
     lambda row: (row["outcome"], row["run_status"]) == ("ledger_failed", None) and ledger_calls(row)[-1:] == ["finish_run"]
     and "finish_run" in row.get("message", ""), {}),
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


def run_graph(env, ledger, execution_id, plants=(), engine=None, request=None):
    """flow_driver.run_flow's place: one run of the graph. `plants` and `engine` are the driver's own and are not read: the graph
    has no plants and its engine is langgraph. `request` is added to the request of the run (the schedule case's trigger)."""
    calls, order = [], []
    before = len(ledger.calls)  # a ledger that outlives an earlier run holds its calls
    paths, unbuilt = set(), []  # as run_flow of the driver keeps them: the objects in the answers of d.PATH_SOURCES, and the keys that are not one

    def remember(output):
        stack = [output]
        while stack:
            item = stack.pop()
            if isinstance(item, (dict, list)) and id(item) not in paths:
                paths.add(id(item))
                stack.extend(item.values() if isinstance(item, dict) else item)

    def step(name, body, tries=1):
        # #147 part 10c: a body that a workflow file can build holds, under each key of d.FILE_PATHS, an object of an earlier answer or
        # null. The same identity rule as the driver's, so a finding that the graph builds in code (equal as a value) is a difference of the row.
        for key in d.FILE_PATHS.get(name, ()):
            if body.get(key) is not None and id(body[key]) not in paths:
                unbuilt.append(f"{name}.{key}")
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
        if name == "investigation-step" and body.get("finding"):
            # The recorded answer of the model for this finding (test data), written as agent_steps of the driver writes it.
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or d.KEPT
            (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
        if name in LOCAL_STEPS:
            doc = local_step(env, ledger, name, body)
        else:
            _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                            config_path=env["runner_config"])
            # A runner answer that is not 200 is not a stop: LangGraph's Runner hands the refusal body over, and the graph takes its
            # `output` (null), as the driver's step does (round 1 of PR 247, field-1 M1).
        calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        if name in d.PATH_SOURCES:
            remember(doc["output"])
        return doc

    def lite(tool, arguments):
        answer = d.lite_call(env, tool, arguments)
        calls.append({"step": f"lite:{tool}", "body": copy.deepcopy(arguments), "answer": answer, "continue": None})
        return answer

    conn = mc.checkpoint_file(str(Path(env["tmp"]) / f"checkpoints-{execution_id}.sqlite"), "run")
    with closing(conn):
        graph = graph_flow.build_graph(step, lite, execution_id).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = graph_flow.run_config(execution_id)
        graph.invoke({"request": {"window_end": d.lite_replay_as_of(), **(request or {})}}, config, durability="sync")
        values = graph.get_state(config).values
        end = graph_flow.run_end(values)
    # #147 part 10a: the ledger step gets the word of finish_run, and its report is in the final state (`finish_input`), where the graph
    # keeps what it made the word of. The row holds it beside the word, as the driver's does, so a wrong or empty report on a stop (the word
    # is failed whatever it holds) is a difference. A run that sent no finish_run has no call to hold it.
    for entry in ledger.calls[before:]:
        if entry["call"]["call"] == "finish_run":
            entry["call"]["report"] = copy.deepcopy((values.get("finish_input") or {}).get("report"))
    ORDERS.append({"order": order, "calls": [c["step"] for c in calls], "sets": copy.deepcopy(values.get("sets"))})
    return {"calls": calls, **end, **({"unbuilt": unbuilt} if unbuilt else {})}


def schedule_problem():
    """CR5: the noted night through the graph with trigger schedule in the request. The problem, or None."""
    before = datetime.now(timezone.utc)
    with mock.patch.object(d, "run_flow", lambda *a, **k: run_graph(*a, request={"trigger": "schedule"}, **k)):
        row = d.play(d.CASES[0])
    after = datetime.now(timezone.utc)
    hours = {when.strftime("%Y-%m-%dT%H:00:00Z") for when in (before, after)}
    window = next(c for c in row["calls"] if c["step"] == "change-review-run-window")
    answer = window["answer"] or {}
    started = [(c["call"].get("started_by"), c["call"].get("scheduled_for")) for c in row["ledger"] if c["call"]["call"] == "start_run"]
    if window["body"].get("trigger") != "schedule":
        return f"the run window body has trigger {window['body'].get('trigger')}"
    if answer.get("started_by") != "schedule" or answer.get("scheduled_for") not in hours:
        return f"the run window answered started_by {answer.get('started_by')} scheduled_for {answer.get('scheduled_for')}, not in {sorted(hours)}"
    if started != [("schedule", answer["scheduled_for"])]:
        return f"start_run sent (started_by, scheduled_for) {started}"
    if (row["outcome"], row["run_status"]) != ("noted", "succeeded"):
        return f"the run ended {row['outcome']} {row['run_status']}"
    # with_engine makes every prefix the fixture's, so the engine word is checked here, before any normalizing.
    if not str(row["run_key"]).startswith("langgraph:"):
        return f"the run key is {row['run_key']}, not langgraph:<execution_id>"
    return None


def attempts_problem():
    """CR7: the noted night through the graph; the sets of the graph's final state hold the attempts of each claim. The problem, or
    None."""
    with mock.patch.object(d, "run_flow", run_graph):
        row = d.play(d.CASES[0])
    sets = ORDERS[-1]["sets"] if ORDERS else None
    claimed = [(c["body"]["change_key"], (c["answer"] or {}).get("attempts")) for c in row["calls"] if c["step"] == "change-review-claim"]
    noted = [(c["body"]["change_key"], c["body"].get("attempts")) for c in row["calls"] if c["step"] == "change-review-write-note"]
    if not sets or any("attempts" not in x for x in sets):
        return f"the final state's sets have no attempts: {json.dumps(sets)[:200]}"
    kept = [(x["change_key"], x["attempts"]) for x in sets if x["state"] != "too_recent"]
    if claimed != [(noted_change_key(), 1)] or kept != claimed or noted != claimed:
        return f"attempts: claim {claimed}, note step {noted}, final state {kept}"
    return None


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


REPO_STOP = "outside the repository"
REPO_CALL = "    if mc.inside_repo(a.checkpoints):"


def repo_problem(module):
    """`module.main` (change_review, or a plant of it) on `run` with a --checkpoints path inside the repository prints one stopped
    line that says the file lives outside the repository, exits 1 and makes no file (no -wal or -shm either), with the runner and
    Lite at a port that nothing listens on. The paths are the plain one, two that come back in through `..`, one through `~` and
    one through a symlink outside the repository. A path in a temporary folder is not refused with that line. Files that a run
    without the check made are removed."""
    token = os.environ.pop("LITE_MCP_TOKEN", None)
    saved_home = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE")}
    saved_cwd = os.getcwd()
    stem = f"in-repo-{uuid.uuid4().hex}"
    # (label, the --checkpoints text, the file a run without the check would make, the working folder (None: the temporary
    # folder), HOME (None: left alone))
    inside = [
        ("plain", str(LANGGRAPH / f"{stem}-plain.sqlite"), LANGGRAPH / f"{stem}-plain.sqlite", None, None),
        ("out-and-back", str(ROOT / ".." / ROOT.name / f"{stem}-back.sqlite"), ROOT / f"{stem}-back.sqlite", None, None),
        ("relative-out-and-back", f"../{ROOT.name}/{stem}-rel.sqlite", ROOT / f"{stem}-rel.sqlite", ROOT, None),
        ("tilde", f"~/{stem}-home.sqlite", LANGGRAPH / f"{stem}-home.sqlite", None, str(LANGGRAPH)),
    ]

    def made(real):
        return list(real.parent.glob(real.name + "*"))

    def run(folder, text, cwd=None, home=None):
        out, err = io.StringIO(), io.StringIO()
        try:
            os.chdir(cwd or folder)
            for name in saved_home:
                if home is not None:
                    os.environ[name] = home
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = module.main(["run", "--checkpoints", text, "--thread", "abc", "--lite-url", "http://127.0.0.1:9/",
                                        "--runner", "http://127.0.0.1:9", "--key-file", str(Path(folder) / "key")])
                except SystemExit as e:
                    code = e.code
        finally:
            os.chdir(saved_cwd)
            for name, value in saved_home.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        return code, out.getvalue().splitlines(), err.getvalue()
    try:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "key").write_text("test-key\n", encoding="utf-8")
            link = Path(folder) / "link"
            try:
                os.symlink(LANGGRAPH, link, target_is_directory=True)
                inside.append(("symlink", str(link / f"{stem}-link.sqlite"), LANGGRAPH / f"{stem}-link.sqlite", None, None))
            except (OSError, NotImplementedError, AttributeError) as e:
                print(f"SKIP change review symlink case: no symlink here ({type(e).__name__})")
            for label, text, real, cwd, home in inside:
                code, lines, err = run(folder, text, cwd, home)
                if code != 1 or len(lines) != 1 or REPO_STOP not in lines[0] or '"stopped"' not in lines[0]:
                    return f"{label}: exit {code}, {len(lines)} lines: {' '.join(lines)[:160]} {err[-120:]}"
                if made(real):
                    return f"{label}: a file was made: {[p.name for p in made(real)]}"
            code, lines, err = run(folder, str(Path(folder) / "outside.sqlite"))
            if any(REPO_STOP in line for line in lines):
                return f"a path in a temporary folder is refused as inside the repository: {' '.join(lines)[:160]}"
    finally:
        for _, _, real, _, _ in inside:
            for left in made(real):
                left.unlink()
        if token is not None:
            os.environ["LITE_MCP_TOKEN"] = token
    return None


def planted_change_review():
    """A copy of change_review.py without the call of the checkpoint check, to run in place of the real module."""
    path = LANGGRAPH / "change_review.py"
    text = path.read_text(encoding="utf-8")
    if text.count(REPO_CALL) != 1:
        raise AssertionError(f"the text of the checkpoint check occurs {text.count(REPO_CALL)} times in change_review.py")
    module = types.ModuleType("change_review_planted")
    module.__file__ = str(path)
    exec(compile(text.replace(REPO_CALL, "    if False:"), str(path), "exec"), module.__dict__)
    return module


def main():
    engine = FIXTURE["engine"]
    want = FIXTURE["cases"]
    cases = [(c.name, c, {}) for c in d.CASES] + [(SECOND_RUN, d.CASES[0], {"after": d.second_run_setup})]
    failed = 0
    names = sorted(n for n, _, _ in cases)
    good = names == sorted(want) and len(names) == 30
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
    for name, case, ledger_of, shape, options in CROSS:
        del ORDERS[:]
        try:
            want_row = d.play(case, ledger=ledger_of(), **options)
            if not shape(want_row):
                problem = f"the driver's row has not the shape of the case: outcome {want_row['outcome']}"
            else:
                with mock.patch.object(d, "run_flow", run_graph):
                    row = d.play(case, ledger=ledger_of(), **options)
                problem = first_difference(d.compact(with_engine(want_row, engine)), d.compact(with_engine(row, engine)))
        except Exception as e:
            problem = f"raised {type(e).__name__}: {str(e)[:300]}"
        failed += bool(problem)
        print(f"FLAG driver {name} {'PASS' if not problem else 'FAIL'}: {problem or 'the graph equal to the driver'}")
        problem = order_problem(ORDERS[-1]) if ORDERS else "the graph did not run"
        failed += bool(problem)
        print(f"FLAG order {name} {'PASS' if not problem else 'FAIL'}: {problem or 'start_run before the first claim, finish_run last'}")
    del ORDERS[:]
    try:
        problem = schedule_problem()
    except Exception as e:
        problem = f"raised {type(e).__name__}: {str(e)[:300]}"
    failed += bool(problem)
    print(f"FLAG schedule noted {'PASS' if not problem else 'FAIL'}: {problem or 'trigger schedule, started_by schedule and scheduled_for to start_run'}")
    problem = order_problem(ORDERS[-1]) if ORDERS else "the graph did not run"
    failed += bool(problem)
    print(f"FLAG order schedule {'PASS' if not problem else 'FAIL'}: {problem or 'start_run before the first claim, finish_run last'}")
    del ORDERS[:]
    try:
        problem = attempts_problem()
    except Exception as e:
        problem = f"raised {type(e).__name__}: {str(e)[:300]}"
    failed += bool(problem)
    print(f"FLAG state attempts {'PASS' if not problem else 'FAIL'}: {problem or 'each set of the final state holds the attempts of its claim'}")
    try:
        problem = repo_problem(graph_flow)
    except Exception as e:
        problem = f"raised {type(e).__name__}: {str(e)[:300]}"
    failed += bool(problem)
    print(f"FLAG checkpoint-in-repo {'PASS' if not problem else 'FAIL'}: {problem or 'every path inside the repository refused with one stopped line'}")
    try:
        problem = repo_problem(planted_change_review())
    except Exception as e:
        problem = f"raised {type(e).__name__}: {str(e)[:300]}"
    caught = bool(problem) and not problem.startswith("raised")
    failed += not caught
    print(f"FLAG plant checkpoint check removed {'PASS' if caught else 'FAIL'}: {problem or 'the plant was not caught'}"[:400])
    print(f"FLAG summary {'PASS' if not failed else 'FAIL'}: {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
