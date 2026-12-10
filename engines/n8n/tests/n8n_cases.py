"""Rules and helpers of the on-call and change review wiring tests that more than one test file reads (#148 part 9). A test file
imports them from here, not from test_oncall_workflow.py, which the removal of the hand wiring deletes.

    the ledger hook over the recording stub: TSQL_ARGUMENT, read_tsql, stub_in_place_of_sqlcmd, ledger_answer
    the comparison of two runs: where, canon, differences
    the rules of an export that no run shows: STEP_LIMITS, KNOWN_TYPE_VERSIONS, SANDBOX_NAME, INDEX_THEN_OPTIONAL, static_problems
    the plant helpers: node, body_replace, row_replace, condition_replace, reroute
    the 504 of a timed out submit: TIMED_OUT

Importing this module puts engines/oncall/tests on the path and loads its flow_driver under the name flow_driver, as the on-call
wiring test did. Nothing here imports LangGraph code. The code is moved from test_oncall_workflow.py as it was.
"""
import json
import re
import sys
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver  # noqa: E402

ledger_step = flow_driver.ledger_step
STEP_LIMITS = {s["name"]: s["timeout_seconds"] for s in json.loads(
    (ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}


TSQL_ARGUMENT = re.compile(r"@(\w+) = (?:N'([^']*)'|'([^']*)'|(\d+)|NULL)")


def read_tsql(tsql):
    """The procedure and the arguments of the T-SQL that ledger_step.py built: a text for N'..' and '..', a number for digits, None for
    NULL. What a procedure of the ledger would receive."""
    procedure = re.search(r"EXECUTE dbo\.run_ledger_(\w+) ", tsql).group(1)
    args = {}
    for m in TSQL_ARGUMENT.finditer(tsql):
        args[m.group(1)] = (m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None
                            else int(m.group(4)) if m.group(4) is not None else None)
    return procedure, args


def stub_in_place_of_sqlcmd(ledger, sent):
    """A sqlcmd_call for ledger_step that reads the T-SQL the step built, checks it against the body the export sent (`sent`), and
    answers with the result row of the procedure (the number of columns of ledger_step.ROW_FIELDS). The recording stub gets the
    body as the export sent it for start_run (scheduled_for and started_by null: the step reads them as a manual run) and for
    finish_run ({stop, report}: the stub picks the word with the ledger step's own rule, and the word must be the one in the T-SQL),
    as the driver's ledger gets them, so the fixture holds the calls the file sends."""
    def sqlcmd_call(procedure, tsql, settings):
        read, args = read_tsql(tsql)
        assert read == procedure, (read, procedure)
        body = {"call": procedure, **args}
        if procedure == "start_run":
            started_by = body.pop("started_by")
            assert body.pop("scheduled_for") is None and started_by == "manual", args
            body = dict(sent)
        if procedure == "finish_run":
            body = dict(sent)
        try:
            answer = ledger.call(body)
        except flow_driver.LedgerError as e:
            raise ledger_step.LedgerFailure("error", f"{procedure} failed: {e}") from None
        if procedure == "start_run":
            return [answer["decision"], args["run_key"], args["workflow_name"], "NULL", "t", "started", "1", args["started_by"]]
        if procedure == "begin_step":
            return [answer["decision"], args["effect_key"], "NULL", args["step_name"], "t", "NULL", str(answer["attempts"])]
        if procedure == "finish_run":
            assert answer["run_status"] == args["run_status"], (answer, args)
            return ["1", args["run_key"], args["run_status"], "t"]
        return ["1", args["effect_key"], args["step_status"], "t"]
    return sqlcmd_call


def ledger_answer(ledger, body):
    """What the ledger step answers to its calls: ledger_step.run_ledger itself, with the argument checks and the choice of the word
    for a finish_run of the new form, over the recording stub (M1 of the review of PR 200: a body of the wrong type, such as a bool
    where the step wants a whole number, is refused here as the step refuses it)."""
    with mock.patch.object(ledger_step, "sqlcmd_call", stub_in_place_of_sqlcmd(ledger, body)):
        out = ledger_step.run_ledger(body, {}, settings={})
    return {"output": out, "continue": out["continue"]}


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


TIMED_OUT = {"exit_code": None, "output": None, "stderr_tail": "", "error": "step oncall-submit timed out after 60 s and was killed"}


KNOWN_TYPE_VERSIONS = {"@n8n/n8n-nodes-langchain.mcpClient": 1.1, "n8n-nodes-base.aggregate": 1, "n8n-nodes-base.httpRequest": 4.2,
                       "n8n-nodes-base.if": 2.2, "n8n-nodes-base.scheduleTrigger": 1.2, "n8n-nodes-base.set": 3.4,
                       "n8n-nodes-base.splitInBatches": 3, "n8n-nodes-base.splitOut": 1, "n8n-nodes-base.webhook": 2}
# The offline run evaluates each expression in `node`, where process and require exist. The expression of n8n runs in a sandbox
# that has neither, so the offline run would pass a node that fails in n8n.
SANDBOX_NAME = re.compile(r"\b(process|require)\b")
# The live run on n8n 2.50.7 (#133): inside a callback, `$json.logs[i]?.output` read undefined for every i, so each log read
# became the fixed "gave no answer" text and the gate answered could not check. The same read in node returns the element, so
# no offline case sees it. The form `($json.logs[i] ?? {}).output` returned the element in n8n, so the export uses it.
INDEX_THEN_OPTIONAL = re.compile(r"\[\s*[A-Za-z_$][\w$]*\s*\]\s*\?\.")


def static_problems(wf, step_limits, lite_tools, triggers):
    """The rules of an export that no run shows and that do not depend on the workflow: the credentials of the runner calls, the
    limits of the nodes against `step_limits` ({step name: seconds}), the calls of Lite that `lite_tools` allows, a schedule that is the
    only node saved switched off, the names and versions of the node types, no process or require in an expression, no index read
    followed by ?., every node reached from `triggers`, and the shape of each If. The change review export
    (test_change_review_workflow.py) uses it too."""
    problems = []
    nodes = {n["name"]: n for n in wf["nodes"]}
    for n in wf["nodes"]:
        if n["type"].endswith("httpRequest"):
            step = n["parameters"]["url"].rsplit("/", 1)[-1]
            if not n["parameters"]["url"].startswith("http://host.docker.internal:5199/steps/") or step not in step_limits:
                problems.append(f"{n['name']}: {n['parameters']['url']} is not a step of steps.json")
                continue
            if n["parameters"]["method"] != "POST" or n["credentials"] != {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}}:
                problems.append(f"{n['name']}: must POST with the credential Step runner key")
            if n["parameters"]["options"]["timeout"] <= step_limits[step] * 1000:
                problems.append(f"{n['name']}: the wait of the node must be longer than the limit of the step")
            if n.get("onError") != "continueRegularOutput" or n["parameters"]["options"]["response"]["response"].get("neverError") is not True:
                problems.append(f"{n['name']}: a refusal must be an answer to read")
        if n["type"].endswith("mcpClient") and n["parameters"]["tool"]["value"] not in lite_tools:
            problems.append(f"{n['name']}: the only call of Lite that the engine makes is {' or '.join(lite_tools)}")
        if n.get("disabled") and n["type"] != "n8n-nodes-base.scheduleTrigger":
            problems.append(f"{n['name']}: only the schedule is saved switched off")
    out = wf["connections"]
    for source, ways in out.items():
        for target in [c["node"] for outs in ways["main"] for c in outs] + ([] if source in nodes else [source]):
            if target not in nodes:
                problems.append(f"the connection of {source} names {target}, which is not a node")
    for n in wf["nodes"]:
        if KNOWN_TYPE_VERSIONS.get(n["type"]) != n["typeVersion"]:
            problems.append(f"{n['name']}: {n['type']} {n['typeVersion']} is not a type and version that this export was made with")
        if n["type"].endswith("httpRequest") and n["parameters"].get("sendBody") is not True:
            problems.append(f"{n['name']}: a step is called with a body")
        if SANDBOX_NAME.search(json.dumps(n["parameters"])):
            problems.append(f"{n['name']}: an expression names process or require, which the sandbox of n8n does not give")
        if INDEX_THEN_OPTIONAL.search(json.dumps(n["parameters"])):
            problems.append(f"{n['name']}: an expression reads an index by a name and then uses ?., which n8n 2.50.7 read as undefined")
    reached, todo = set(), list(triggers)
    while todo:
        name = todo.pop()
        if name not in reached:
            reached.add(name)
            todo += [c["node"] for outs in out.get(name, {"main": []})["main"] for c in outs]
    problems += [f"{n} is never reached" for n in nodes if n not in reached]
    for n in wf["nodes"]:
        if n["type"].endswith(".if") and [len(o) for o in out.get(n["name"], {"main": []})["main"]] != [1, 1]:
            problems.append(f"{n['name']}: both ways of an If must lead somewhere")
        if n["type"].endswith(".if"):
            # M2: the offline run reads only the left value of the first condition and asks whether it is true, so every If must be
            # exactly that: one condition, "boolean is true", combinator and, strict types. Then the offline reading is the whole node.
            c = n["parameters"]["conditions"]
            operator = c["conditions"][0]["operator"] if len(c["conditions"]) == 1 else {}
            if (len(c["conditions"]) != 1 or (operator.get("type"), operator.get("operation")) != ("boolean", "true") or
                    c.get("combinator") != "and" or c["options"].get("typeValidation") != "strict"):
                problems.append(f"{n['name']}: an If is one condition, boolean is true, combinator and, strict types")
    return problems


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
