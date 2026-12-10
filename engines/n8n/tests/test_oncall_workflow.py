"""The wiring test of the on-call workflow, engines/n8n/workflows/oncall.json (on-call part 6, #133, design #126).

    python engines/n8n/tests/test_oncall_workflow.py

The export is run offline by n8n_offline.py (the nodes in the order of the connections, every expression evaluated by `node`), with the
real step runner steps, the replay of Lite and the recorded model of engines/oncall/tests/flow_driver.py, and the recording ledger stub
of that file in place of SQL Server. Its rows are checked against engines/oncall/tests/parity.json, the output of the reference
driver, and its scenarios against a run of the driver itself. Each rule of the workflow has a case, and each case has a planted
defect, a changed node that the named case must catch (PLANTS).

The one difference from the fixture is the run key, `n8n:<execution_id>` here and `step-runner:<execution_id>` in the file (R2 on #126).
The ledger step takes finish_run in part 3's form ({stop, report}, no outcomes) and picks the word itself, and the export sends
start_run with scheduled_for and started_by null (GW32 on #148, part 8-0). The ledger hook below runs ledger_step.run_ledger itself
on each body that the export sends (its argument checks, the choice of the word, the T-SQL), and only the sqlcmd call is replaced
by a reader of the T-SQL that calls the recording stub with the body the export sent, so the stub holds the calls of the fixture.

One end differs from the reference driver (M3 of the review of PR 200): when the runner times a step out (it answers 504), the export
reads the body of the 504 as the answer of the step, as n8n does with "Never Error", so a timed out submit stops with the runner-made
stop {status error, outcome null} (GW33 point 3 on #148), sends finish_run failed and leaves the effect key begun. The driver raises in the step() of run_flow and sends no finish_run. The export keeps its
end (R5: the ledger takes failed while a step is started), and case_submit_timed_out pins it.
"""
import copy
import json
import random
import re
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


def make_run_flow(workflow, overrides=None):
    """A replacement for flow_driver.run_flow that runs the export. `overrides` gives the whole answer of a step by name, for the
    ends that the replay cannot make (a submit that is not served, a bad input)."""
    def run_flow(env, ledger, execution_id, plants=()):
        run = {"calls": [], "outcome": None, "run_status": None, "run_key": f"n8n:{execution_id}"}

        def step(name, body):
            if name == "run-ledger":
                answer = ledger_answer(ledger, body)
                if body["call"] == "finish_run" and answer["output"]["status"] == "ok":
                    run["run_status"] = ledger.calls[-1]["answer"]["run_status"]
                return answer
            if overrides and name in overrides:
                doc = overrides[name]
            else:
                if name == "investigation-step":
                    model = env["case"].model or flow_driver.model_text(67300)
                    finding = body["finding"]
                    env["models"].mkdir(parents=True, exist_ok=True)
                    (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
                # A status other than 200 is not a stop of the run: the HTTP Request node has "Never Error", so n8n reads the body
                # (a 504 has output null and no continue) as the answer of the step.
                http_status, doc = step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), flow_driver.ROOT,
                                                        config_path=env["step_configs"].get(name, env["runner_config"]))
            run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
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


def stop_of(got):
    """The `stop` of the finish_run that the run sent (None for a run that went through, and when no finish_run was sent)."""
    ends = [c["call"] for c in got["ledger"] if c["call"]["call"] == "finish_run"]
    return ends[-1]["stop"] if ends else "no finish_run"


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
                differences("stop", stop_of(got), {"step": "run-ledger", "status": "error", "outcome": "ledger_failed"}) +
                differences("ledger calls", names, ["start_run", "begin_step", "finish_step", "finish_run"]))
    if problems:
        return problems
    return (differences("the run row ends failed", got["ledger"][-1]["answer"]["run_status"], "failed") +
            differences("finish_step answer", got["ledger"][2]["answer"]["status"], "error"))


LOG_TEXT = {
    "line": "the log read gave no answer: the log tool refused the read (test)",
    "none": "the log read gave no answer: the step stopped and gave no line that says why",
}


def case_failed_log_read(wf, mode):
    """#210: a log read that stops with no collection_log makes the text of #192 (written by lite-to-gate from the whole answer that
    the export sends, since part 8-0), the stop line of the answer (mode line) or the text for no line (mode none), the text of the
    driver and of the morning check: the row of the driver is the check. The body of the gate mapping holds a record {row, log}
    for each read, in the order of the reads."""
    want = flow_driver.play(CASES["submitted-report"], read_gives=mode)
    got = play(wf, "submitted-report", read_gives=mode)
    problems = differences("failed read " + mode, as_fixture(got), want)
    gate = [c for c in got["calls"] if c["step"] == "morning-check-lite-to-gate"]
    if len(gate) != 1:
        return problems + [f"failed read {mode}: {len(gate)} calls of the gate mapping, expected 1"]
    reads = [c["body"] for c in got["calls"] if c["step"] == "morning-check-read-collection-log"]
    logs = gate[0]["body"]["logs"]
    return problems + differences("failed read " + mode + " rows", [r["row"] for r in logs], reads)


LOG_PREFIX = flow_driver.step_records.NO_LOG + ": "
LOG_CUT = 1224  # the cut of the node, in code points: lite_to_gate cuts at 200 after it hides the token (the morning-check export too)
BREAKS = ["\n", "\r\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]  # every break the node splits on
BLANKS = ["", " ", "\t", " ", " ", " ", "　", "\x1f", "\x85", " ", "\n"]
NOT_BLANK = ["﻿", "​"]  # str.strip of Python does not take these as blank, and the node's pattern does not either
GOOD_LOG = {"status": "ok", "runs": [{"run_id": 1, "outcome": "ok"}]}


def fixed_answers():
    """The answers of the runner to one log read, by name: the branches of the node, one at a time and the edges of each."""
    long_line = "z" * (LOG_CUT + 76)
    answers = {
        "a good answer with collection_log": {"status": "ok", "continue": True, "output": {"collection_log": GOOD_LOG, "messages": ["m"]}},
        "a good answer, a failed tail and an error beside it": {"output": {"collection_log": GOOD_LOG}, "stderr_tail": "a\nb", "error": "e"},
        "an empty collection_log": {"output": {"collection_log": {}, "messages": ["the log is empty"]}},
        "an empty collection_log and no line": {"output": {"collection_log": {}}},
        "a null collection_log": {"output": {"collection_log": None, "messages": ["gone"]}},
        "a collection_log that is an empty list": {"output": {"collection_log": [], "messages": ["gone"]}},
        "a collection_log that is empty text": {"output": {"collection_log": "", "messages": ["gone"]}},
        "a collection_log that is zero": {"output": {"collection_log": 0, "messages": ["gone"]}},
        "a collection_log that is text": {"output": {"collection_log": "x"}},
        "one message": {"output": {"messages": ["the log tool refused the read"]}},
        "several messages": {"output": {"messages": ["one", "two", "three"]}},
        "messages with blank ones between": {"output": {"messages": ["one", " ", "", "\t　", "two", "\x1f"]}},
        "messages that are only blank": {"output": {"messages": [" ", "", " "]}, "stderr_tail": "from stderr"},
        "messages that are not text": {"output": {"messages": [3, None, ["a"], {"b": 1}, True, "kept"]}},
        "messages that are not text, nothing else": {"output": {"messages": [3, None]}, "error": "the error"},
        "messages the blank test does not take": {"output": {"messages": ["one", *NOT_BLANK, "two"]}},
        "messages that are not a list": {"output": {"messages": "not a list"}, "stderr_tail": "tail"},
        "messages with a long line": {"output": {"messages": [long_line]}},
        "messages that join past the cut": {"output": {"messages": ["a" * 1000, "b" * 400]}},
        "an astral line past the cut": {"output": {"messages": ["\U0001F600" * (LOG_CUT + 1)]}},
        "a line of exactly the cut": {"output": {"messages": ["y" * LOG_CUT]}},
        "a line one past the cut": {"output": {"messages": ["y" * (LOG_CUT + 1)]}},
        "no messages": {"output": {"messages": []}, "stderr_tail": "only the tail"},
        "no messages key": {"output": {"other": 1}, "error": "runner error"},
        "output null": {"output": None, "stderr_tail": "Traceback\n  File x\nValueError: why", "error": "no json"},
        "output missing": {"stderr_tail": "one\ntwo"},
        "output is a list": {"output": ["a"], "stderr_tail": "t"},
        "output is text": {"output": "text", "error": "e"},
        "stderr_tail with several lines": {"stderr_tail": "first\nsecond\nthird"},
        "stderr_tail with blank lines": {"stderr_tail": "first\n\n  \nlast\n\n \t\n"},
        "stderr_tail that is only blank": {"stderr_tail": " \n\n\t", "error": "the error"},
        "stderr_tail with CRLF": {"stderr_tail": "a\r\nb\r\n\r\n"},
        "stderr_tail that is not text": {"stderr_tail": 5, "error": "e"},
        "stderr_tail that is a list": {"stderr_tail": ["a", "b"]},
        "stderr_tail empty": {"stderr_tail": "", "error": "e"},
        "an error that is text": {"error": "the runner refused"},
        "an error that is blank": {"error": "  \t"},
        "an error that is empty text": {"error": ""},
        "an error that is an object with a message": {"error": {"message": "the call threw"}},
        "an error that is an object with no message": {"error": {"code": 5}},
        "an error that is a list": {"error": ["a"]},
        "an error that is a number": {"error": 5},
        "an error that is null": {"error": None},
        "a long error": {"error": long_line},
        "a long last line of stderr_tail": {"stderr_tail": "short\n" + long_line},
        "nothing at all": {},
        "status and continue only": {"status": "error", "continue": False},
        "null": None,
        "a list": ["a list"],
        "an empty list": [],
        "text": "an answer that is text",
        "a number": 7,
        "true": True,
    }
    for i, sep in enumerate(BREAKS):
        answers[f"stderr_tail broken by break {i}"] = {"stderr_tail": f"first{sep}middle{sep}last{sep}{sep}"}
        answers[f"stderr_tail with a blank line between break {i}"] = {"stderr_tail": f"first{sep}{sep}last"}
    for i, blank in enumerate(BLANKS):
        answers[f"stderr_tail with blank {i} as the last line"] = {"stderr_tail": f"real\n{blank}"}
        answers[f"an error that is blank {i}"] = {"error": blank, "stderr_tail": blank}
    return answers


def generated_answers(count, seed=218):
    """`count` answers made from the same parts with a fixed seed: the same answers on every run."""
    rng = random.Random(seed)
    words = ["alpha", "the log tool refused the read", "back\\slash", "tab\there", "café", "\U0001F600\U0001F4A5", "a;b", "x" * 300,
             "q" * 1300, "﻿bom", "​", "end."]

    def text():
        return rng.choice(words + BLANKS + NOT_BLANK)

    def messages():
        return [rng.choice([text(), text(), 3, None, ["a"], {"k": "v"}, True]) for _ in range(rng.randint(0, 4))]

    def tail():
        return rng.choice(BREAKS).join(text() for _ in range(rng.randint(0, 4))) + rng.choice(["", "\n", "\r\n", "\n\n"])

    def error():
        return rng.choice([text(), text(), {"message": text()}, {"message": 5}, {"code": 1}, None, 5, ["e"]])

    def output():
        kind = rng.randrange(8)
        if kind == 0:
            return None
        if kind == 1:
            return rng.choice(["text", 5, ["a"], True])
        out = {}
        if rng.random() < 0.7:
            out["messages"] = messages() if rng.random() < 0.9 else rng.choice(["m", 3, None, {}])
        if kind == 2:
            out["collection_log"] = rng.choice([GOOD_LOG, {}, [], "", 0, None, "x", {"status": "empty", "runs": []}, [1], False])
        return out

    made = []
    for _ in range(count):
        if rng.random() < 0.05:
            made.append(rng.choice([None, [1, 2], "text", 5, True, []]))
            continue
        answer = {}
        if rng.random() < 0.9:
            answer["output"] = output()
        if rng.random() < 0.6:
            answer["stderr_tail"] = tail() if rng.random() < 0.9 else rng.choice([5, None, ["a"]])
        if rng.random() < 0.6:
            answer["error"] = error()
        if rng.random() < 0.3:
            answer["status"] = "error"
        made.append(answer)
    return made


def entry_problems(answer, got, want):
    """Also used by test_morning_check_workflow.py (the morning check export still writes the text of a failed read in a node).
    How the entry of the export (got) differs from the one the driver writes (want), for one answer. The driver writes the text of
    #192 with the escapes of mc.shown and no cut, and lite_to_gate hides the token and cuts at 200 after it reads the entry; the node
    writes the raw line cut at 1224 code points. So the text of the node, escaped as the driver escapes, is the driver's text, up to
    the cut."""
    if want != flow_driver.step_records.failed_log(answer):  # a collection_log that the answer gave: kept as it is, by both
        return [] if got == want else [f"the collection_log is {got!r}, the driver keeps {want!r}"]
    if not (isinstance(got, dict) and set(got) == {"status", "message"} and isinstance(got["message"], str)
            and got["message"].startswith(LOG_PREFIX)):
        return [f"the entry is {got!r}, the driver writes {want!r}"]
    body = got["message"][len(LOG_PREFIX):]
    line = flow_driver.step_records.stop_line(answer) or flow_driver.step_records.NO_STOP_LINE
    shown = LOG_PREFIX + flow_driver.step_records.mc.shown(body)
    cut = len(line) > LOG_CUT
    if got["status"] != want["status"]:
        return [f"the status is {got['status']!r}, the driver writes {want['status']!r}"]
    if cut and len(body) != LOG_CUT:
        return [f"the line is cut at {len(body)} code points, not {LOG_CUT}"]
    if (not cut and shown != want["message"]) or (cut and not want["message"].startswith(shown)):
        return [f"the text is {got['message'][:120]!r}, the driver writes {want['message'][:120]!r}"]
    return []


def evaluate_logs(wf, answers):
    """The body of "Lite to gate input" for each answer: the node's jsonBody evaluated by `node` (one process for all of them), with a
    Window answer of one log read and `$json.logs` holding the one answer."""
    body = node(wf, "Lite to gate input")["parameters"]["jsonBody"]
    window = {"Window": {"executed": True, "items": [
        {"output": {"entry": {"server": "s1", "collection_logs": {}}, "log_reads": [{"collector": "c1"}]}}]}}
    ev = n8n_offline.Evaluator()
    try:
        return [json.loads(ev.value(body, {"logs": [a]}, window, "Aggregate", "e1")) for a in answers]
    finally:
        ev.close()


def case_failed_log_answers(wf):
    """#218, as part 8-0 changes it: the text of a failed read is written by lite-to-gate, so the node sends the whole answer of the
    runner for one log read, whatever it holds (a fixed list of answers and a few hundred made with a fixed seed), in the record
    {row, log} with the read as the row, and the entry without collection_logs."""
    fixed = fixed_answers()
    answers = list(fixed.values()) + generated_answers(400)
    names = list(fixed) + [f"generated {i}" for i in range(400)]
    problems = []
    for name, answer, got in zip(names, answers, evaluate_logs(wf, answers)):
        want = {"server": "s1", "logs": [{"row": {"collector": "c1"}, "log": answer}]}
        if got != want:
            problems.append(f"{name} {json.dumps(answer)[:100]}: the body is {json.dumps(got)[:160]}")
    return problems[:6] + ([f"... {len(problems)} answers differ"] if problems else [])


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
    return (problems + differences(outcome + " end", (got["outcome"], got["run_status"]), (outcome, "failed")) +
            differences(outcome + " stop", stop_of(got), {"step": "oncall-submit", "status": NOT_SENT[outcome]["status"], "outcome": outcome}))


TIMED_OUT = {"exit_code": None, "output": None, "stderr_tail": "", "error": "step oncall-submit timed out after 60 s and was killed"}


def case_submit_timed_out(wf):
    """M3: a runner timeout of the submit (the body of the 504, output null). n8n reads that body as the answer, so the run ends
    step_failed with start_run, begin_step and finish_run failed, and the effect key stays begun (no finish_step). The driver raises
    at this point and sends no finish_run: this is the one end where the export differs from it, and the end of the export is kept."""
    ledger = flow_driver.LedgerStub()
    got = play(wf, "submitted-report", ledger=ledger, overrides={"oncall-submit": TIMED_OUT})
    names = [c["call"]["call"] for c in got["ledger"]]
    key = next(iter(ledger.steps))
    return (differences("end", (got["outcome"], got["run_status"]), (None, "failed")) +
            differences("stop", stop_of(got), {"step": "oncall-submit", "status": "error", "outcome": None}) +
            differences("ledger calls", names, ["start_run", "begin_step", "finish_run"]) +
            differences("the key stays begun", ledger.steps[key]["status"], "started") +
            differences("no submit file", got["submit_file"], None))


def case_freed_then_refused(wf):
    """A finish_step failed that the ledger refuses (after a freed outcome) ends ledger_failed and sends finish_run failed, as a
    refused finish_step finished does ("Step freed?" false)."""
    ledger = flow_driver.LedgerStub()
    ledger.failing = {"finish_step"}
    out = {**NOT_SENT["submit_refused"], "lite_status": None, "reasons": []}
    got = play(wf, "submitted-report", ledger=ledger, overrides={"oncall-submit": {"output": out, "continue": False}})
    return (differences("end", (got["outcome"], got["run_status"]), ("ledger_failed", "failed")) +
            differences("ledger calls", [c["call"]["call"] for c in got["ledger"]], ["start_run", "begin_step", "finish_step", "finish_run"]))


def case_attempt_of_a_takeover(wf):
    """Both finish_step nodes send the attempt that begin_step gave: a key that an earlier attempt left failed is taken over with
    attempt 2, and the stub refuses a finish_step with another number."""
    problems = []
    out = {**NOT_SENT["submit_refused"], "lite_status": None, "reasons": []}
    for status, overrides in (("finished", None), ("failed", {"oncall-submit": {"output": out, "continue": False}})):
        got = play(wf, "submitted-report", ledger=held_ledger("failed"), overrides=overrides)
        sent = [(c["call"]["attempt"], c["call"]["step_status"], c["answer"]["status"]) for c in got["ledger"] if c["call"]["call"] == "finish_step"]
        problems += differences(status + " finish_step", sent, [(2, status, "ok")])
    return problems


def case_already_succeeded(wf):
    """A run key that already ended succeeded stops before any step, with no finish_run, as the driver does."""
    keys = {"driver": "step-runner:fixed-run", "n8n": "n8n:fixed-run"}
    ledgers = {name: flow_driver.LedgerStub() for name in keys}
    for name, ledger in ledgers.items():
        ledger.runs[keys[name]] = "succeeded"
    want = flow_driver.play(CASES["submitted-report"], ledger=ledgers["driver"], execution_id="fixed-run")
    got = play(wf, "submitted-report", ledger=ledgers["n8n"], execution_id="fixed-run")
    return (differences("already_succeeded", as_fixture(got), want) +
            differences("already_succeeded end", (got["outcome"], got["run_status"]), ("already_succeeded", None)))


def case_investigation_failed(wf):
    """An investigation that answers error stops the run failed with investigation_failed, and nothing is reported or submitted. The
    stop is the answer of the step oncall-investigation-check (GW33 point 4 on #148), named for that step, and the wiring sends that
    step the investigation's output as `{"investigation": <output>}`. A step that gave no output sends {"investigation": null}, and
    the run is the driver's (the same calls, the same stop)."""
    out = {"status": "error", "continue": False, "outcome": None, "reasons": []}
    got = play(wf, "submitted-report", overrides={"investigation-step": {"output": out, "continue": False}})
    steps = [c["step"] for c in got["calls"]]
    check = [c for c in got["calls"] if c["step"] == "oncall-investigation-check"]
    problems = (differences("end", (got["outcome"], got["run_status"]), ("investigation_failed", "failed")) +
                differences("stop", stop_of(got), {"step": "oncall-investigation-check", "status": "error", "outcome": "investigation_failed"}) +
                differences("check body", [c["body"] for c in check], [{"investigation": out}]) +
                differences("no report", [s for s in steps if s in ("investigation-report", "oncall-write-report", "oncall-submit")], []))
    if problems:
        return problems
    return differences("no output", as_fixture(play(wf, "submitted-report", silent_investigation=True)),
                       flow_driver.play(CASES["submitted-report"], silent_investigation=True))


# The entries of the lookup of "Stopped, step answer" that the oncall steps reach (the node before the stop, and the step that the stop
# must name: a wrong entry gives a wrong `stop.step`, and the ledger takes any word, so only this case sees it). The entry of the new
# check step, "Investigation check passed?", is pinned by case_investigation_failed.
STOP_STEPS = [
    ("Window ok?", "oncall-window"),
    ("Mapped?", "morning-check-lite-to-gate"),
    ("Finding made?", "investigation-request-to-finding"),
    ("Report made?", "investigation-report"),
    ("Report written?", "oncall-write-report"),
    ("Key freed?", "oncall-submit"),
]


def case_stop_steps(wf, only=None):
    """Each step that stops the run through "Stopped, step answer" is named in the stop (`stop.step`) with its own status and outcome,
    and a step with no output stops {status error, outcome null} (GW33 point 3 on #148). The poll that gives no output ends the
    run with a null outcome and no ledger call. `only` is one node of STOP_STEPS (a plant of one entry runs one step, not all), "poll"
    for the poll alone, or None for all."""
    problems = []
    for node_name, step in [] if only == "poll" else [e for e in STOP_STEPS if only in (None, e[0])]:
        # "Key freed?" is the false way of the submit: an outcome that does not free the key, so no finish_step is sent
        refused = {"status": "error", "continue": False, "outcome": "word_of_" + step.replace("-", "_"), "lite_status": None, "reasons": []}
        for label, doc, want in (("answer", {"output": refused, "continue": False}, {"step": step, "status": "error", "outcome": refused["outcome"]}),
                                 ("no output", {"output": None, "continue": None}, {"step": step, "status": "error", "outcome": None})):
            got = play(wf, "submitted-report", overrides={step: doc})
            problems += differences(f"{node_name} {label} stop", stop_of(got), want)
            problems += differences(f"{node_name} {label} end", got["outcome"], want["outcome"])
    if only in (None, "poll"):
        got = play(wf, "submitted-report", overrides={"investigation-request-pick": {"output": None, "continue": None}})
        problems += differences("no output poll", (got["outcome"], got["ledger"]), (None, []))
    return problems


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


def case_static(wf):
    """The rules that no run shows, for the on-call export: the general ones (static_problems), the trigger, the schedule and the
    settings against config.json."""
    problems = static_problems(wf, STEP_LIMITS, [flow_driver.LIST_TOOL], ["Run by webhook", "Every minute"])
    nodes = {n["name"]: n for n in wf["nodes"]}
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


def bare_log_text(wf):
    """The plant of #210 as part 8-0 has it: the node sends each read's output where the whole answer belongs, so the stop line of a
    failed read is lost."""
    body_replace("Lite to gate input", "log: $json.logs[i] }", "log: ($json.logs[i] ?? {}).output }")(wf)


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


def lookup_replace(key, step):
    """The plant: the lookup of "Stopped, step answer" names `step` for the stop that comes after the node `key`."""
    def change(wf):
        r = next(r for r in node(wf, "Stopped, step answer")["parameters"]["assignments"]["assignments"] if r["name"] == "step")
        old = re.search(r"'" + re.escape(key) + r"': '([a-z-]+)'", r["value"])
        assert old, key
        r["value"] = r["value"].replace(old.group(0), f"'{key}': '{step}'")
    return change


def wiring_checks_the_investigation(wf):
    """The plant: the wiring decides itself whether the investigation stops the run (the rule that the step has), and skips the step."""
    wf["connections"]["Investigation"]["main"][0][0]["node"] = "Investigation check passed?"
    condition_replace("Investigation check passed?", "$json.output?.continue === true",
                      "$json.output?.continue === true || ['ok', 'empty', 'unavailable', 'not_collected'].includes($json.output?.status)")(wf)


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
    ("finish_run sends an outcome word of its own", body_replace("End run", "report: $('Report')", "outcomes: [$json.outcome], report: $('Report')"), ("row", "submitted-report")),
    ("finish_run sends no report", body_replace("End run", "$('Report').isExecuted ? $('Report').first().json : null", "null"), ("row", "submitted-report")),
    ("finish_run sends the run word in place of the stop and the report", body_replace("End run", "stop: $json.went_on === true ? null : { step: $json.step, status: $json.status, outcome: $json.outcome }, report: $('Report').isExecuted ? $('Report').first().json : null", "run_status: 'succeeded'"), ("row", "submitted-report")),
    ("the stop names a node and not the step", row_replace("Stopped, submit answer", "step", "'oncall-submit'", "'Submit'"), ("freed", "submit_refused")),
    # GW33 on #148: the success end, the stop at the investigation and a step with no output
    ("the success end sends the stop {oncall-submit, ok, submitted}", reroute("Step finished?", 0, "Stopped, submit answer"), ("row", "submitted-report")),
    ("the success end sends the stop in the form of a run that stopped", body_replace("End run", "$json.went_on === true ? null :", ""), ("row", "submitted-report")),
    ("the wiring keeps its own investigation check and skips the new step", wiring_checks_the_investigation, ("investigation", None)),
    ("the check step is sent the output of the step before it", body_replace("Investigation check", "investigation: $json.output", "investigation: $json"), ("investigation", None)),
    ("a step with no output stops with the outcome step_failed", lambda wf: [row_replace(n, "outcome", "?? null", "?? 'step_failed'")(wf) for n in (
        "Stopped, no run", "Stopped, step answer", "Stopped, submit answer")], ("stopsteps", None)),
    ("a refused finish_step names a node and not run-ledger", row_replace("Stopped, finish_step refused", "step", "'run-ledger'", "'Submit'"), ("refused", None)),
    *[(f"the stop after {key} names {'oncall-write-report' if step != 'oncall-write-report' else 'oncall-window'}", lookup_replace(
        key, "oncall-write-report" if step != "oncall-write-report" else "oncall-window"), ("stopsteps", key)) for key, step in STOP_STEPS],
    ("the stop after the check names investigation-step", lookup_replace("Investigation check passed?", "investigation-step"), ("investigation", None)),
    ("start_run leaves out scheduled_for and started_by", body_replace("Start run", ", scheduled_for: null, started_by: null", ""), ("row", "submitted-report")),
    ("lite-to-gate gets the entry with collection_logs beside logs", body_replace("Lite to gate input", "k !== 'collection_logs'", "k !== 'never'"), ("row", "submitted-report")),
    ("lite-to-gate gets the output of each read, not the whole answer", bare_log_text, ("row", "submitted-report")),
    ("the check-input record leaves out investigate", body_replace("Check input", "finding: $('To finding').first().json.output.check_finding,", "finding: Object.fromEntries(Object.entries($('To finding').first().json.output.check_finding).filter(([k]) => k !== 'investigate')),"), ("row", "submitted-report")),
    ("the gate is ignored", condition_replace("Gate passed?", "$('Gate').first().json.output?.continue === true", "true"), ("row", "collector-gap")),
    ("the gate is not given to the report", body_replace("Report", "gate: $('Gate').first().json.output ?? null", "gate: null"), ("row", "collector-gap")),
    ("the number check is skipped", reroute("Check passed?", 0, "Report"), ("row", "invented-number")),
    ("a log is read by an index and ?. as n8n 2.50.7 read as undefined", body_replace("Lite to gate input", "log: $json.logs[i] }", "log: $json.logs[i]?.output }"), ("static", None)),
    ("max_brief_bytes differs from config.json", row_replace("Settings", "max_brief_bytes", "8192", "4096"), ("static", None)),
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
    ("a failed investigation goes on to a report", condition_replace("Investigation check passed?", "=== true", "!== 'never'"), ("investigation", None)),
    ("the webhook has no key", lambda wf: node(wf, "Run by webhook")["parameters"].update(authentication="none"), ("static", None)),
    ("the schedule is on", lambda wf: node(wf, "Every minute").pop("disabled"), ("static", None)),
    ("the families differ from config.json", row_replace("Settings", "families", '["blocking"]', '["blocking", "deadlock"]'), ("static", None)),
    ("a node is cut off the graph", reroute("Report made?", 0, None), ("static", None)),
    ("a bool where the ledger step wants a whole number", body_replace("Begin submit", "take_over_stale: 1", "take_over_stale: true"), ("row", "submitted-report")),
    ("Key freed? tests boolean is false", lambda wf: node(wf, "Key freed?")["parameters"]["conditions"]["conditions"][0]["operator"].update(operation="false"), ("static", None)),
    ("Submit sent? has a second condition that is false", lambda wf: node(wf, "Submit sent?")["parameters"]["conditions"]["conditions"].append(
        {"id": "second", "leftValue": "={{ false }}", "rightValue": "", "operator": {"type": "boolean", "operation": "true", "singleValue": True}}), ("static", None)),
    ("a timed out submit is read as sent", condition_replace("Submit sent?", "=== true", "!== false"), ("timeout", None)),
    ("a refused finish_step after a freed outcome is ignored", reroute("Step freed?", 1, "Stopped, submit answer"), ("freedrefused", None)),
    ("finish_step finished sends attempt 1", body_replace("Finish step, finished", "attempt: $('Begin submit').first().json.output.attempts", "attempt: 1"), ("attempt", None)),
    ("finish_step failed sends attempt 1", body_replace("Finish step, failed", "attempt: $('Begin submit').first().json.output.attempts", "attempt: 1"), ("attempt", None)),
    ("an already succeeded run is read as a ledger failure", condition_replace("Already succeeded?", "=== 'already_succeeded'", "=== 'never'"), ("succeeded", None)),
    ("a failed log read with a stop line loses the line", bare_log_text, ("failedlog", "line")),
    ("a failed log read with no stop line loses the whole answer", bare_log_text, ("failedlog", "none")),
    ("the node sends only the output of the answers it is given", bare_log_text, ("failedlogs", None)),
    ("a connection names a node that is not there", lambda wf: wf["connections"]["Submit"]["main"][0][0].update(node="Submit sent"), ("static", None)),
    ("a node has a version that the export was not made with", lambda wf: node(wf, "Settings").update(typeVersion=99), ("static", None)),
    ("an If has an operator that does not exist", lambda wf: node(wf, "Window ok?")["parameters"]["conditions"]["conditions"][0]["operator"].update(operation="bogus"), ("static", None)),
    ("an expression names process", condition_replace("Window ok?", "$json.output?.continue === true", "process.pid > 0 && $json.output?.continue === true"), ("static", None)),
    ("an expression names require", condition_replace("Window ok?", "$json.output?.continue === true", "require('fs') && $json.output?.continue === true"), ("static", None)),
    ("a step is called with no body", lambda wf: node(wf, "Submit")["parameters"].update(sendBody=False), ("static", None)),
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
    if kind == "stopsteps":
        return guarded(case_stop_steps, wf, arg)
    if kind == "timeout":
        return guarded(case_submit_timed_out, wf)
    if kind == "freedrefused":
        return guarded(case_freed_then_refused, wf)
    if kind == "attempt":
        return guarded(case_attempt_of_a_takeover, wf)
    if kind == "succeeded":
        return guarded(case_already_succeeded, wf)
    if kind == "failedlog":
        return guarded(case_failed_log_read, wf, arg)
    if kind == "failedlogs":
        return guarded(case_failed_log_answers, wf)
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

    def test_each_step_that_stops_the_run_is_named_in_the_stop(self):
        self.check("stopsteps")

    def test_a_submit_that_the_runner_timed_out_ends_failed_and_leaves_the_key_begun(self):
        self.check("timeout")

    def test_a_refused_finish_step_after_a_freed_outcome_ends_ledger_failed(self):
        self.check("freedrefused")

    def test_finish_step_sends_the_attempt_of_begin_step(self):
        self.check("attempt")

    def test_a_run_key_that_already_succeeded_stops_with_no_finish_run(self):
        self.check("succeeded")

    def test_a_failed_log_read_writes_the_text_of_the_driver_with_the_stop_line_or_the_no_line_text(self):
        for mode in LOG_TEXT:
            with self.subTest(mode):
                self.check("failedlog", mode)

    def test_the_node_sends_each_log_answer_whole_over_many_answers(self):
        self.check("failedlogs")


class Plants(unittest.TestCase):
    def test_each_planted_defect_fails_its_case(self):
        for label, change, (kind, arg) in PLANTS:
            with self.subTest(label):
                wf = copy.deepcopy(WORKFLOW)
                change(wf)
                self.assertNotEqual(run_case(wf, kind, arg), [], f"the case {kind} {arg} did not catch: {label}")


if __name__ == "__main__":
    unittest.main()
