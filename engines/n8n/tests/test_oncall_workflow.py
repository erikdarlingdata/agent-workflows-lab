"""The wiring test of the on-call workflow, engines/n8n/workflows/oncall.json (on-call part 6, #133, design #126).

    python engines/n8n/tests/test_oncall_workflow.py

The export is run offline by n8n_offline.py (the nodes in the order of the connections, every expression evaluated by `node`), with the
real step runner steps, the replay of Lite and the recorded model of engines/oncall/tests/flow_driver.py, and the recording ledger stub
of that file in place of SQL Server. Its rows are checked against engines/oncall/tests/parity.json, the output of the reference
driver, and its scenarios against a run of the driver itself. Each rule of the workflow has a case, and each case has a planted
defect, a changed node that the named case must catch (PLANTS).

The one difference from the fixture is the run key, `n8n:<execution_id>` here and `step-runner:<execution_id>` in the file (R2 on #126).
The ledger step takes finish_run in its new form (stop, report, outcomes) and picks the word itself, so the ledger hook below does
what the ledger step does: it picks the word with ledger_step.pick_run_status and sends the stub the finish_run of the old form that
the fixture holds.
"""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver  # noqa: E402
import n8n_offline  # noqa: E402

ledger_step = flow_driver.ledger_step
step_runner = flow_driver.step_runner
WORKFLOW_FILE = ROOT / "engines" / "n8n" / "workflows" / "oncall.json"
WORKFLOW = json.loads(WORKFLOW_FILE.read_bytes().decode("utf-8"))
PARITY = json.loads(flow_driver.PARITY.read_text(encoding="utf-8"))
CONFIG = json.loads((ROOT / "engines" / "oncall" / "config.json").read_text(encoding="utf-8"))
STEP_LIMITS = {s["name"]: s["timeout_seconds"] for s in json.loads(
    (ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}
CASES = {c.name: c for c in flow_driver.CASES}
REQUEST_ID = json.loads((flow_driver.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
FREED = ["submit_refused", "submit_not_served", "bad_input"]


def ledger_answer(ledger, body):
    """What the ledger step answers to its calls, over the recording stub. A finish_run of the new form is turned into the old form
    by the real pick_run_status, as the ledger step does before it calls the procedure."""
    body = dict(body)
    if body["call"] == "finish_run" and "stop" in body:
        status = ledger_step.pick_run_status(body, body["workflow_name"])[0]
        body = {"call": "finish_run", "workflow_name": body["workflow_name"], "run_status": status, "run_key": body["run_key"]}
    try:
        answer = ledger.call(body)
    except flow_driver.LedgerError as e:
        return {"output": {"status": "error", "continue": False, "messages": [str(e)]}, "continue": False}
    goes_on = answer.get("decision") in ("started", "restarted", "resumed", "go") if body["call"] in ("start_run", "begin_step") else True
    return {"output": {**answer, "continue": goes_on}, "continue": goes_on}


def make_run_flow(workflow, overrides=None):
    """A replacement for flow_driver.run_flow that runs the export. `overrides` gives the whole answer of a step by name, for the
    ends that the replay cannot make (a submit that is not served, a bad input)."""
    def run_flow(env, ledger, execution_id, plants=()):
        run = {"calls": [], "outcome": None, "run_status": None, "run_key": f"n8n:{execution_id}"}

        def step(name, body):
            if name == "run-ledger":
                answer = ledger_answer(ledger, body)
                if body["call"] == "finish_run" and answer["output"]["status"] == "ok":
                    run["run_status"] = ledger.calls[-1]["call"]["run_status"]
                return answer
            if overrides and name in overrides:
                doc = overrides[name]
            else:
                if name == "investigation-step":
                    model = env["case"].model or flow_driver.model_text(67300)
                    finding = body["finding"]
                    env["models"].mkdir(parents=True, exist_ok=True)
                    (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
                http_status, doc = step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), flow_driver.ROOT,
                                                        config_path=env["step_configs"].get(name, env["runner_config"]))
                if http_status != 200:
                    raise RuntimeError(f"step {name} gave {http_status}")
            run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
            if name == "investigation-request-pick" and env["case"].preclaim and doc["output"].get("continue"):
                # another agent takes the request between the pick and the claim (the case of the fixture, made by the test)
                flow_driver.lite_call(env, flow_driver.oc.CLAIM_TOOL, {"request_id": doc["output"]["request"]["request_id"],
                                                                        "agent_id": "another-agent"})
            return doc

        def lite(tool, arguments):
            answer = flow_driver.lite_call(env, tool, arguments)
            run["calls"].append({"step": "lite:" + tool, "body": arguments, "answer": answer, "continue": None})
            return answer

        offline = n8n_offline.Run(workflow, step, lite, execution_id)
        order = offline.run()
        run["outcome"] = offline.seen[order[-1]]["items"][0].get("outcome")
        # The reference driver fills collection_logs in the dict that it holds as the answer of oncall-window, so the fixture shows the
        # answer of that step with its logs in. The same answer is recorded here (the entry that was sent on to the gate).
        windows = [c for c in run["calls"] if c["step"] == "oncall-window"]
        gates = [c for c in run["calls"] if c["step"] == "morning-check-lite-to-gate"]
        if windows and gates and windows[0]["answer"]:
            windows[0]["answer"]["entry"]["collection_logs"] = copy.deepcopy(gates[0]["body"]["collection_logs"])
        return run
    return run_flow


def play(workflow, case, overrides=None, **options):
    with mock.patch.object(flow_driver, "run_flow", make_run_flow(workflow, overrides)):
        return flow_driver.play(CASES[case] if isinstance(case, str) else case, **options)


def as_fixture(row):
    """The row with the run key of the fixture, for a run of the engine n8n."""
    return json.loads(json.dumps(row).replace("n8n:<execution_id>", "step-runner:<execution_id>"))


def where(got, want, path="row"):
    """The path of the first difference between two values, with both sides."""
    if isinstance(got, dict) and isinstance(want, dict) and got.keys() == want.keys():
        for key in sorted(got):
            if got[key] != want[key]:
                return where(got[key], want[key], f"{path}.{key}")
    if isinstance(got, list) and isinstance(want, list) and len(got) == len(want):
        for i, (g, w) in enumerate(zip(got, want)):
            if g != w:
                return where(g, w, f"{path}[{i}]")
    if isinstance(got, str) and isinstance(want, str):
        at = next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), min(len(got), len(want)))
        return f"{path}: the texts differ at {at}: expected {want[max(0, at - 40):at + 60]!r}, got {got[max(0, at - 40):at + 60]!r}"
    return f"{path}: expected {json.dumps(want, sort_keys=True)[:240]}, got {json.dumps(got, sort_keys=True)[:240]}"


def canon(value):
    """The value with every text that holds a JSON object or list replaced by what it parses to. JavaScript writes 3.0 as 3, so a
    claim that went through n8n has `3` in a field that holds JSON text (the `detail` of the finding) where Python wrote `3.0`: the
    two texts are the same document."""
    if isinstance(value, dict):
        return {k: canon(v) for k, v in value.items()}
    if isinstance(value, list):
        return [canon(v) for v in value]
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return canon(json.loads(value))
        except ValueError:
            return value
    return value


def differences(label, got, want):
    got, want = canon(got), canon(want)
    return [] if got == want else [f"{label}: " + where(got, want)]


def guarded(function, *args, **kwargs):
    """The problems of a case, where an exception of the run is one (a planted node can break the run)."""
    try:
        return function(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        return [f"the run raised {e.__class__.__name__}: {str(e)[:200]}"]


# ------------------------------------------------------------------------------------------------------------ the cases

def case_row(wf, name):
    """The recorded case `name` makes the rows of parity.json: the ordered calls with their bodies and answers, the file that the
    submit wrote, the local files and the ledger calls."""
    if name == "second-run-no-open-request":
        got = play(wf, "submitted-report", after=flow_driver.second_run_setup)
    else:
        got = play(wf, name)
    return differences(name, as_fixture(got), PARITY["cases"][name])


def row_of_driver(scenario, **options):
    return flow_driver.play(CASES["submitted-report"], **options)


SCENARIOS = {
    "dead submit (submit_failed)": {"dead_submit": True},
    "lease lost (submit_refused)": {"refused_submit": True},
    "submit died after Lite took it (no output)": {"dying_submit": True},
}


def case_scenario(wf, label):
    """The same end and the same ledger calls as the reference driver, for a submit that fails in the way of the scenario."""
    options = SCENARIOS[label]
    want = row_of_driver(label, **options)
    got = play(wf, "submitted-report", **options)
    return differences(label, as_fixture(got), want)


def held_ledger(status):
    ledger = flow_driver.LedgerStub()
    ledger.steps[f"submit:{REQUEST_ID}"] = {"status": status, "run_key": "another-run", "attempts": 1, "began": 0.0, "stale_after": 900}
    return ledger


def case_begin_decisions(wf):
    """already_done ends already_submitted (succeeded) and in_progress ends submit_in_progress (incomplete), with no submit and no
    finish_step, as the driver does."""
    problems = []
    for status, outcome, run_status in (("finished", "already_submitted", "succeeded"), ("started", "submit_in_progress", "incomplete")):
        want = flow_driver.play(CASES["submitted-report"], ledger=held_ledger(status))
        got = play(wf, "submitted-report", ledger=held_ledger(status))
        problems += differences(outcome, as_fixture(got), want)
        problems += differences(outcome + " end", (got["outcome"], got["run_status"]), (outcome, run_status))
        problems += differences(outcome + " calls", [c["step"] for c in got["calls"]].count("oncall-submit"), 0)
    return problems


def case_ledger_down(wf, call):
    """A ledger call that fails: start_run ends ledger_failed with no finish_run, begin_step ends ledger_failed and finish_run failed,
    like the driver."""
    ledger = flow_driver.LedgerStub()
    ledger.failing = {call}
    want = flow_driver.play(CASES["submitted-report"], ledger=ledger)
    ledger = flow_driver.LedgerStub()
    ledger.failing = {call}
    got = play(wf, "submitted-report", ledger=ledger)
    return differences(call + " down", as_fixture(got), want)


def case_finish_step_refused(wf):
    """#193: a finish_step that the ledger refuses ends ledger_failed and sends finish_run failed, and the step key stays started."""
    ledger = flow_driver.LedgerStub()
    ledger.failing = {"finish_step"}
    got = play(wf, "submitted-report", ledger=ledger)
    names = [c["call"]["call"] for c in got["ledger"]]
    problems = (differences("end", (got["outcome"], got["run_status"]), ("ledger_failed", "failed")) +
                differences("ledger calls", names, ["start_run", "begin_step", "finish_step", "finish_run"]))
    if problems:
        return problems
    return (differences("the run row ends failed", got["ledger"][-1]["call"]["run_status"], "failed") +
            differences("finish_step answer", got["ledger"][2]["answer"]["status"], "error"))


NOT_SENT = {
    "submit_refused": {"status": "error", "continue": False, "outcome": "submit_refused"},
    "submit_not_served": {"status": "precondition", "continue": False, "outcome": "submit_not_served"},
    "bad_input": {"status": "precondition", "continue": False, "outcome": "bad_input"},
    "submit_failed": {"status": "error", "continue": False, "outcome": "submit_failed"},
}


def case_key_freed(wf, outcome):
    """The effect key is freed (finish_step failed) only after the three ends where the report surely did not go: the ledger calls
    are start_run, begin_step, finish_step failed, finish_run failed for those, and no finish_step for any other end."""
    out = {**NOT_SENT[outcome], "lite_status": None, "reasons": []}
    got = play(wf, "submitted-report", overrides={"oncall-submit": {"output": out, "continue": False}})
    freed = outcome in FREED
    names = [c["call"]["call"] for c in got["ledger"]]
    want = ["start_run", "begin_step"] + (["finish_step"] if freed else []) + ["finish_run"]
    problems = differences(outcome + " ledger calls", names, want)
    if problems:
        return problems
    if freed:
        problems += differences(outcome + " step status", got["ledger"][2]["call"]["step_status"], "failed")
    return problems + differences(outcome + " end", (got["outcome"], got["run_status"]), (outcome, "failed"))


def case_investigation_failed(wf):
    """An investigation that answers error stops the run failed with investigation_failed, and nothing is reported or submitted."""
    out = {"status": "error", "continue": False, "outcome": None, "reasons": []}
    got = play(wf, "submitted-report", overrides={"investigation-step": {"output": out, "continue": False}})
    steps = [c["step"] for c in got["calls"]]
    return (differences("end", (got["outcome"], got["run_status"]), ("investigation_failed", "failed")) +
            differences("no report", [s for s in steps if s in ("investigation-report", "oncall-write-report", "oncall-submit")], []))


def case_static(wf):
    """The rules that no run shows: the credentials, the trigger, the settings against config.json, the limits of the nodes, the
    names of the steps, and a graph with no node that is never reached and no If with one way."""
    problems = []
    nodes = {n["name"]: n for n in wf["nodes"]}
    for n in wf["nodes"]:
        if n["type"].endswith("httpRequest"):
            step = n["parameters"]["url"].rsplit("/", 1)[-1]
            if not n["parameters"]["url"].startswith("http://host.docker.internal:5199/steps/") or step not in STEP_LIMITS:
                problems.append(f"{n['name']}: {n['parameters']['url']} is not a step of steps.json")
                continue
            if n["parameters"]["method"] != "POST" or n["credentials"] != {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}}:
                problems.append(f"{n['name']}: must POST with the credential Step runner key")
            if n["parameters"]["options"]["timeout"] <= STEP_LIMITS[step] * 1000:
                problems.append(f"{n['name']}: the wait of the node must be longer than the limit of the step")
            if n.get("onError") != "continueRegularOutput" or n["parameters"]["options"]["response"]["response"].get("neverError") is not True:
                problems.append(f"{n['name']}: a refusal must be an answer to read")
        if n["type"].endswith("mcpClient") and n["parameters"]["tool"]["value"] != flow_driver.LIST_TOOL:
            problems.append(f"{n['name']}: the only call of Lite that the engine makes is {flow_driver.LIST_TOOL}")
        if n.get("disabled") and n["type"] != "n8n-nodes-base.scheduleTrigger":
            problems.append(f"{n['name']}: only the schedule is saved switched off")
    hook = nodes["Run by webhook"]
    if (hook["parameters"].get("authentication") != "headerAuth" or hook["parameters"].get("path") != "oncall" or
            hook["credentials"]["httpHeaderAuth"]["name"] != "Morning check webhook key"):
        problems.append("the webhook needs Header Auth with the credential Morning check webhook key")
    schedule = nodes["Every minute"]
    if schedule.get("disabled") is not True or schedule["parameters"]["rule"]["interval"] != [
            {"field": "minutes", "minutesInterval": CONFIG["poll_minutes"]}]:
        problems.append("the schedule is switched off and fires every poll_minutes of config.json")
    rows = {r["name"]: r["value"] for r in nodes["Settings"]["parameters"]["assignments"]["assignments"]}
    if json.loads(rows["families"][4:-3]) != CONFIG["families"] or int(rows["max_brief_bytes"][4:-3]) != CONFIG["max_brief_bytes"]:
        problems.append("Settings must hold the families and max_brief_bytes of engines/oncall/config.json")
    if rows["ledger_run_key"] != "={{ 'n8n:' + $execution.id }}":
        problems.append("the run key is n8n:<execution id>")
    out = wf["connections"]
    reached, todo = set(), ["Run by webhook", "Every minute"]
    while todo:
        name = todo.pop()
        if name not in reached:
            reached.add(name)
            todo += [c["node"] for outs in out.get(name, {"main": []})["main"] for c in outs]
    problems += [f"{n} is never reached" for n in nodes if n not in reached]
    for n in wf["nodes"]:
        if n["type"].endswith(".if") and [len(o) for o in out.get(n["name"], {"main": []})["main"]] != [1, 1]:
            problems.append(f"{n['name']}: both ways of an If must lead somewhere")
    return problems


# ------------------------------------------------------------------------------------------------------------ the plants

def node(wf, name):
    return next(n for n in wf["nodes"] if n["name"] == name)


def body_replace(name, old, new):
    def change(wf):
        p = node(wf, name)["parameters"]
        assert old in p["jsonBody"], (name, old)
        p["jsonBody"] = p["jsonBody"].replace(old, new)
    return change


def row_replace(name, row, old, new):
    def change(wf):
        r = next(r for r in node(wf, name)["parameters"]["assignments"]["assignments"] if r["name"] == row)
        assert old in r["value"], (name, row, old)
        r["value"] = r["value"].replace(old, new)
    return change


def condition_replace(name, old, new):
    def change(wf):
        c = node(wf, name)["parameters"]["conditions"]["conditions"][0]
        assert old in c["leftValue"], (name, old)
        c["leftValue"] = c["leftValue"].replace(old, new)
    return change


def reroute(src, out, dst):
    def change(wf):
        wf["connections"][src]["main"][out] = [{"node": dst, "type": "main", "index": 0}] if dst else []
    return change


# (what the plant changes, the change, the case that must fail)
PLANTS = [
    ("the lease is 300 seconds", body_replace("Begin submit", "stale_after_seconds: 900", "stale_after_seconds: 300"), ("row", "submitted-report")),
    ("a stale claim is not taken over", body_replace("Begin submit", "take_over_stale: 1", "take_over_stale: 0"), ("row", "submitted-report")),
    ("the effect key is not submit:<request_id>", body_replace("Begin submit", "effect_key: 'submit:'", "effect_key: 'send:'"), ("row", "submitted-report")),
    ("the run key has no engine", row_replace("Settings", "ledger_run_key", "'n8n:' + ", ""), ("static", None)),
    ("the workflow name is morning-check", body_replace("Start run", "workflow_name: 'oncall'", "workflow_name: 'morning-check'"), ("row", "submitted-report")),
    ("finish_step ends a good submit failed", body_replace("Finish step, finished", "step_status: 'finished'", "step_status: 'failed'"), ("row", "submitted-report")),
    ("finish_run sends no outcome word", body_replace("End run", "outcomes: [$json.outcome]", "outcomes: []"), ("row", "submitted-report")),
    ("the gate is ignored", condition_replace("Gate passed?", "$('Gate').first().json.output?.continue === true", "true"), ("row", "collector-gap")),
    ("the gate is not given to the report", body_replace("Report", "gate: $('Gate').first().json.output ?? null", "gate: null"), ("row", "collector-gap")),
    ("the number check is skipped", reroute("Check passed?", 0, "Report"), ("row", "invented-number")),
    ("the collection logs are not merged into the entry", body_replace("Lite to gate input", "r.collector, $json.logs[i]?.output?.collection_log ??", "r.collector, null ??"), ("row", "submitted-report")),
    ("a refused claim goes on", condition_replace("Claimed?", "$json.output?.continue === true", "true"), ("row", "already-claimed")),
    ("an empty poll goes on", condition_replace("Request picked?", "$json.output?.continue === true", "true"), ("row", "second-run-no-open-request")),
    ("the submit has no effect key", reroute("Report written?", 0, "Submit"), ("row", "submitted-report")),
    ("the outcome is read from another node", row_replace("Run ended", "outcome", "$('Run end').first().json.outcome", "$('Run end').first().json.status"), ("row", "submitted-report")),
    ("already_done is read as in progress", row_replace("Stopped, begin decided", "outcome", "'already_done'", "'never'"), ("begin", None)),
    ("in_progress is read as already_submitted", row_replace("Stopped, begin decided", "outcome", "'submit_in_progress'", "'already_submitted'"), ("begin", None)),
    ("a failed begin_step is read as a decision", condition_replace("Ledger answered?", "=== 'ok'", "!== 'ok'"), ("down", "begin_step")),
    ("a failed start_run goes on", reroute("Run started?", 1, "Window"), ("down", "start_run")),
    ("a refused finish_step sends no finish_run", reroute("Stopped, finish_step refused", 0, None), ("refused", None)),
    ("a refused finish_step is ignored", reroute("Step finished?", 1, "Stopped, submit answer"), ("refused", None)),
    ("submit_not_served leaves the key begun", condition_replace("Key freed?", "'submit_not_served', ", ""), ("freed", "submit_not_served")),
    ("bad_input leaves the key begun", condition_replace("Key freed?", ", 'bad_input'", ""), ("freed", "bad_input")),
    ("submit_failed frees the key", condition_replace("Key freed?", "'bad_input'", "'bad_input', 'submit_failed'"), ("freed", "submit_failed")),
    ("submit_refused leaves the key begun", condition_replace("Key freed?", "'submit_refused', ", ""), ("freed", "submit_refused")),
    ("a failed investigation goes on to a report", condition_replace("Investigation failed?", "!== true", "=== 'never'"), ("investigation", None)),
    ("the webhook has no key", lambda wf: node(wf, "Run by webhook")["parameters"].update(authentication="none"), ("static", None)),
    ("the schedule is on", lambda wf: node(wf, "Every minute").pop("disabled"), ("static", None)),
    ("the families differ from config.json", row_replace("Settings", "families", '["blocking"]', '["blocking", "deadlock"]'), ("static", None)),
    ("a node is cut off the graph", reroute("Report made?", 0, None), ("static", None)),
]


def run_case(wf, kind, arg):
    if kind == "row":
        return guarded(case_row, wf, arg)
    if kind == "scenario":
        return guarded(case_scenario, wf, arg)
    if kind == "begin":
        return guarded(case_begin_decisions, wf)
    if kind == "down":
        return guarded(case_ledger_down, wf, arg)
    if kind == "refused":
        return guarded(case_finish_step_refused, wf)
    if kind == "freed":
        return guarded(case_key_freed, wf, arg)
    if kind == "investigation":
        return guarded(case_investigation_failed, wf)
    return guarded(case_static, wf)


class Wiring(unittest.TestCase):
    def check(self, kind, arg=None):
        self.assertEqual(run_case(copy.deepcopy(WORKFLOW), kind, arg), [])

    def test_static_rules(self):
        self.check("static")

    def test_the_recorded_cases_make_the_rows_of_parity_json(self):
        for name in list(CASES) + ["second-run-no-open-request"]:
            with self.subTest(name):
                self.check("row", name)

    def test_a_failed_submit_ends_like_the_reference_driver(self):
        for label in SCENARIOS:
            with self.subTest(label):
                self.check("scenario", label)

    def test_begin_step_decisions(self):
        self.check("begin")

    def test_a_ledger_that_is_down(self):
        for call in ("start_run", "begin_step"):
            with self.subTest(call):
                self.check("down", call)

    def test_a_refused_finish_step_ends_ledger_failed_and_sends_finish_run_failed(self):
        self.check("refused")

    def test_the_key_is_freed_only_when_the_report_surely_did_not_go(self):
        for outcome in NOT_SENT:
            with self.subTest(outcome):
                self.check("freed", outcome)

    def test_a_failed_investigation_stops_the_run(self):
        self.check("investigation")


class Plants(unittest.TestCase):
    def test_each_planted_defect_fails_its_case(self):
        for label, change, (kind, arg) in PLANTS:
            with self.subTest(label):
                wf = copy.deepcopy(WORKFLOW)
                change(wf)
                self.assertNotEqual(run_case(wf, kind, arg), [], f"the case {kind} {arg} did not catch: {label}")


if __name__ == "__main__":
    unittest.main()
