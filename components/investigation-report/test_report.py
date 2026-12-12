"""Tests for report.py. Run: python components/investigation-report/test_report.py

Two kinds of test:

1. Every case in cases/ gives the result that the case expects, every submit that
   the step makes is one that Lite's submit_investigation_report accepts (the seven
   arguments and its limits), and the command line stops the work on bad input and
   on a crash of the step.
2. Planted defects, one at a time. Each one is a rule of the report that is easy to
   get wrong: a gate that did not pass, an investigation that was not read, a number
   that was not found, the agent's text that must stay out. The test fails if a
   planted defect passes every check, because checks that pass a broken step prove
   nothing.
"""
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unicodedata
import unittest
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import report  # noqa: E402

REAL_FROMISOFORMAT = __import__("datetime").datetime.fromisoformat
CASES_DIR = os.path.join(HERE, "cases")
REPORT = os.path.join(HERE, "report.py")

# The fewest cases the folder holds. A wrong path or a lost file would make the
# case test run nothing and pass, so the count is checked too.
MIN_CASES = 139

# Lite's submit_investigation_report: the arguments this step sends, the verdicts and the limits
# (PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs).
# The seven arguments, in the order Lite's SubmitInvestigationReport takes them (the order is pinned, not sorted).
SUBMIT_ORDER = ["request_id", "claim_id", "report_format", "verdict", "root_cause", "evidence", "summary"]
# The names of the arguments that a repeated tool call may carry into the evidence (the tools of
# components/investigation-step/tools.json), and the most units of one text value.
ARGUMENT_NAMES = {
    "server_name", "hours_back", "database_name", "as_of", "limit", "top", "bucket_minutes", "collector_name",
    "wait_type", "tag", "min_dop", "full_text", "full_detail", "full_graph", "parallel_only",
}
MAX_ARGUMENT_UNITS = 128
VERDICTS = {"real", "false_positive", "needs_person"}
MAX_SUMMARY = 4000
MAX_ROOT_CAUSE = 8000
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_VALUE = 1000
MAX_EVIDENCE_BYTES = 32768
FIXED_START = "Could not check."


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()
CASE_INPUTS = {name: case["input"] for name, case in CASES}


RUNNER_STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")


def runner_top_level(exit_code, output):
    """The (status, continue) that the step runner takes from a step's output: top_level in engines/step-runner/step_runner.py,
    copied here because a component never imports an engine. An output with no status word of the six, no boolean continue,
    an exit code other than 0 with continue true, or error with continue true is read as an error that stops."""
    if not isinstance(output, dict):
        return "error", False
    status, cont = output.get("status"), output.get("continue")
    if status not in RUNNER_STATUS_WORDS or not isinstance(cont, bool):
        return "error", False
    if exit_code != 0 and cont:
        return "error", False
    if status == "error" and cont:
        return "error", False
    return status, cont


def units(text):
    """The length of text in UTF-16 units, which is how Lite counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def reject_constant(name):
    raise ValueError(f"{name} is not JSON")


def longest_string(value):
    longest = 0
    stack = [value]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str):
            longest = max(longest, units(value))
    return longest


def submit_problems(submit):
    """One line for each way that a submit is not one that Lite accepts."""
    problems = []
    if list(submit) != SUBMIT_ORDER:
        problems.append(f"the arguments are {list(submit)}, expected {SUBMIT_ORDER}")
        return problems
    if submit["report_format"] != 1 or isinstance(submit["report_format"], bool):
        problems.append(f"report_format is {submit['report_format']!r}, expected 1")
    if submit["verdict"] not in VERDICTS:
        problems.append(f"verdict {submit['verdict']!r} is not one of Lite's")
    for field, limit in (("summary", MAX_SUMMARY), ("root_cause", MAX_ROOT_CAUSE)):
        text = submit[field]
        if not isinstance(text, str) or not text.strip():
            problems.append(f"{field} is blank")
        elif units(text.strip()) > limit:
            problems.append(f"{field} is {units(text.strip())} UTF-16 units, over {limit}")
    if not isinstance(submit["evidence"], str):
        problems.append("evidence is not the text of a JSON array")
        return problems
    try:
        items = json.loads(submit["evidence"], parse_constant=reject_constant)
    except ValueError:
        return problems + ["evidence is not JSON"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_EVIDENCE_ITEMS:
        return problems + [f"evidence is not a list of 1 to {MAX_EVIDENCE_ITEMS} items"]
    for index, item in enumerate(items):
        if set(item) != {"tool", "arguments", "key_numbers", "basis"}:
            problems.append(f"evidence item {index} has the fields {sorted(item)}")
            continue
        if not isinstance(item["tool"], str) or not item["tool"].strip():
            problems.append(f"evidence item {index} has no tool")
        if not isinstance(item["arguments"], dict):
            problems.append(f"evidence item {index} arguments is not an object")
        if not isinstance(item["key_numbers"], str):
            problems.append(f"evidence item {index} key_numbers is not text")
        if item["basis"] not in ("verified", "inferred"):
            problems.append(f"evidence item {index} basis is {item['basis']!r}")
    if longest_string(items) > MAX_EVIDENCE_VALUE:
        problems.append(f"evidence has a string over {MAX_EVIDENCE_VALUE} UTF-16 units")
    # Lite counts the bytes of the evidence as PostgreSQL prints it: ", " and ": " between members, text in UTF-8.
    stored = len(json.dumps(items, ensure_ascii=False).encode("utf-8", "surrogatepass"))
    if stored > MAX_EVIDENCE_BYTES:
        problems.append(f"evidence is {stored} bytes as stored, over {MAX_EVIDENCE_BYTES}")
    return problems


def evidence_rows(submit):
    return [[item["tool"], item["key_numbers"], item["basis"]] for item in json.loads(submit["evidence"])]


# Lite's maskLiterals setting masks the text from an apostrophe to the next one (or to the end of the text when there is
# no next one) as a SQL literal when a report is read back, so one unclosed apostrophe in a fixed sentence cuts the
# text (#214: the closing sentence was read back as "agent'?'"). A right single
# quotation mark is checked too, so a reworded sentence cannot swap one for the other.
APOSTROPHES = ("'", chr(0x2019))


def apostrophe_problems(submit):
    """One line for each argument of a submit with the fixed text that holds an apostrophe. Call it only for a submit
    whose text is the fixed text of the step: the agent's own text may hold any character."""
    return [f"{name} holds an apostrophe: {submit[name][:200]!r}"
            for name in ("root_cause", "summary", "evidence") if any(mark in submit[name] for mark in APOSTROPHES)]


def fixed_evidence_problems(submit):
    """One line for each entry of the evidence that the step wrote itself (basis inferred: a part that was not read, the gate,
    the investigation not run) with an apostrophe in its tool or key_numbers. The entries of a cited value are not these:
    their text is a value of the data."""
    return [f"evidence holds an apostrophe: {item!r}"[:300] for item in json.loads(submit["evidence"])
            if (item["basis"] == "inferred" or item["tool"] == "collection-health-gate") and any(mark in item["tool"] + item["key_numbers"] for mark in APOSTROPHES)]


# A fixed text names the numbers, fields, values, tools and parts that the agent wrote, each in a checked shape and
# each marked as one the step could not check. So a sentence that says none of the agent's text is sent is false on
# those submits: the closing sentence says only that the summary is not sent (the second seat's review of the #214 fix).
# The sentence may say what is not sent as "text", "words", "write-up", "summary", or by what the agent wrote or said (#123, PR 219:
# "Nothing the agent wrote is sent" passed when only the first three words were listed).
NONE_OF_THE_TEXT_IS_SENT = re.compile(r"\b(none|no|nothing)\b[^.]*\b(text|words|write-up|summary|wrote|written|said|says)\b[^.]*\bsent\b", re.IGNORECASE)


def false_claim_problems(submit):
    """One line for each sentence of a fixed-text submit that claims none of the agent's text is sent. Call it only for
    a submit whose text is the fixed text of the step."""
    return [f"{name} claims none of the text is sent: {sentence!r}"
            for name in ("root_cause", "summary") for sentence in re.split(r"(?<=\.) ", submit[name])
            if NONE_OF_THE_TEXT_IS_SENT.search(sentence)]


def summary_is_the_agents(submit, case_input):
    """True when the summary of a submit is the text of the agent, false when it is the fixed text of the step."""
    result = (case_input.get("investigation") or {}).get("result") or {}
    agent_summary = result.get("summary")
    return isinstance(agent_summary, str) and submit["summary"] == agent_summary.strip()


def case_problems(output, expect, case_input):
    """One line for each way that an output differs from what its case expects."""
    problems = []
    for field in ("status", "continue"):
        if output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    if output.get("continue") is True and output.get("status") != "ok":
        problems.append("continue is true with a status other than ok")
    # The outcome word of a stop (#126 R1): none when a report is ready, one word when not.
    if output.get("outcome") != (None if output.get("continue") is True else "report_not_made"):
        problems.append(f"outcome is {output.get('outcome')!r} with continue {output.get('continue')!r}")
    code = 0 if output.get("continue") is True else 1
    accepted = runner_top_level(code, output)
    if accepted != (output.get("status"), output.get("continue")):
        problems.append(f"the runner would read this output as {accepted!r}, not as its own status and continue")
    if output.get("continue") is not True and output.get("submit") is not None:
        problems.append("a submit is given with continue not true")
    if "reasons" in expect and output.get("reasons") != expect["reasons"]:
        problems.append(f"reasons are {output.get('reasons')!r}, expected {expect['reasons']!r}")
    for needle in expect.get("reasons_contain", []):
        if not any(needle in reason for reason in output.get("reasons", [])):
            problems.append(f"no reason contains {needle!r}: {output.get('reasons')!r}")
    submit = output.get("submit")
    if expect["status"] != "ok" or submit is None:
        if expect["status"] == "ok":
            problems.append("no submit")
        return problems

    shape = submit_problems(submit)
    if shape:
        return problems + shape
    claim = case_input["claim"]
    if (submit["request_id"], submit["claim_id"]) != (claim["request_id"], claim["claim_id"]):
        problems.append("request_id or claim_id is not the one of the claim")
    if "verdict" in expect and submit["verdict"] != expect["verdict"]:
        problems.append(f"verdict is {submit['verdict']!r}, expected {expect['verdict']!r}")
    text_is_the_agents = summary_is_the_agents(submit, case_input)
    if "agent_text" in expect:
        if text_is_the_agents != expect["agent_text"]:
            problems.append(f"the agent's text is {'in' if text_is_the_agents else 'not in'} the summary, expected the opposite")
        if submit["root_cause"] != submit["summary"]:
            problems.append("root_cause and summary differ")
        if not expect["agent_text"] and not submit["summary"].startswith(FIXED_START):
            problems.append("the text is not the fixed text")
    if submit["verdict"] != "needs_person" and not text_is_the_agents:
        problems.append(f"the verdict {submit['verdict']!r} goes out with a text that is not the agent's")
    if not text_is_the_agents:
        problems.extend(apostrophe_problems(submit))
        problems.extend(false_claim_problems(submit))
    if "evidence" in expect and evidence_rows(submit) != expect["evidence"]:
        problems.append(f"evidence is {evidence_rows(submit)!r}, expected {expect['evidence']!r}")
    if "evidence_count" in expect and len(evidence_rows(submit)) != expect["evidence_count"]:
        problems.append(f"{len(evidence_rows(submit))} evidence items, expected {expect['evidence_count']}")
    # The input of a call is the agent's text: a report that does not carry the agent's text carries no argument, and one
    # that does carries only the known names, each with a number, a flag or a short plain text.
    for item in json.loads(submit["evidence"]):
        if not text_is_the_agents and item["arguments"]:
            problems.append(f"the arguments of {item['tool']} are {item['arguments']!r} in a report without the agent's text")
        for name, value in item["arguments"].items():
            plain = isinstance(value, (bool, int, float)) or (isinstance(value, str) and units(value) <= MAX_ARGUMENT_UNITS
                                                              and re.fullmatch(r"[A-Za-z0-9_.:+\\\-]+", value))
            if name not in ARGUMENT_NAMES or not plain:
                problems.append(f"argument {name!r} of {item['tool']} is not a known name with a plain value")
    for tool, argument_list in expect.get("argument_lists", {}).items():
        found = [item["arguments"] for item in json.loads(submit["evidence"]) if item["tool"] == tool]
        if found != argument_list:
            problems.append(f"arguments of {tool} are {found!r}, expected {argument_list!r}")
    for tool, arguments in expect.get("arguments", {}).items():
        found = [item["arguments"] for item in json.loads(submit["evidence"]) if item["tool"] == tool]
        if found != [arguments]:
            problems.append(f"arguments of {tool} are {found!r}, expected {[arguments]!r}")
    for item in json.loads(submit["evidence"]):
        if "key_numbers_max" in expect and units(item["key_numbers"]) > expect["key_numbers_max"]:
            problems.append(f"key_numbers is {units(item['key_numbers'])} UTF-16 units")
        for needle in expect.get("key_numbers_contains", []):
            if needle not in item["key_numbers"]:
                problems.append(f"key_numbers lacks {needle!r}")
    for needle in expect.get("summary_contains", []):
        if needle not in submit["summary"]:
            problems.append(f"the summary lacks {needle!r}: {submit['summary'][:200]!r}")
    for needle in expect.get("reasons_exclude", []):
        if needle in json.dumps(output.get("reasons", [])):
            problems.append(f"the reasons hold {needle!r}")
    for needle in expect.get("submit_excludes", []):
        if needle in json.dumps(submit):
            problems.append(f"the submit holds {needle!r}")
    if "summary_length" in expect and units(submit["summary"]) != expect["summary_length"]:
        problems.append(f"the summary is {units(submit['summary'])} UTF-16 units, expected {expect['summary_length']}")
    return problems


def crash_problems():
    """A crash inside the step must make no report: status error, continue false, exit code 1."""
    stdout = io.StringIO()
    stdin = io.StringIO(json.dumps(CASE_INPUTS["clean-real.json"]))
    with mock.patch.object(report, "choose_verdict", side_effect=RuntimeError("planted crash")):
        code = report.main(["report.py"], stdin, stdout)
    output = json.loads(stdout.getvalue())
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("continue") is not False or output.get("submit") is not None:
        problems.append("a crash made a report")
    if output.get("outcome") != "report_not_made":
        problems.append(f"outcome is {output.get('outcome')!r}, expected 'report_not_made'")
    if runner_top_level(code, output) != ("error", False):
        problems.append("the runner does not read a crash as error and stop")
    return problems


def nest(depth):
    """Arrays nested depth levels deep, built in a loop so no parser is involved."""
    value = []
    for _ in range(depth):
        value = [value]
    return value


def loads_raising(text, *args, **kwargs):
    raise RecursionError("test")


def deep_problems():
    """A nest too deep for the parser, or one the parser reads, stops with a precondition and no report."""
    found = []
    deep = copy.deepcopy(CASE_INPUTS["clean-real.json"])
    deep["claim"]["lease_until"] = nest(2000)
    for label, loads in (("a parser that stops", loads_raising), ("a parser that reads it", lambda text, *a, **k: deep)):
        stdout = io.StringIO()
        with mock.patch.object(json, "loads", loads):
            code = report.main(["report.py"], io.StringIO("[]"), stdout)
        output = json.loads(stdout.getvalue())
        if (code, output.get("status"), output.get("continue"), output.get("submit")) != (1, "precondition", False, None):
            found.append(f"{label}: exit {code}, {output.get('status')!r}, {output.get('continue')!r}")
        if output.get("reasons") != [report.TOO_DEEP]:
            found.append(f"{label}: reasons are {output.get('reasons')!r}")
    return found


def python_310_problems():
    """Python 3.10 reads a fraction of three or six digits only, and Lite writes seven. This reads times as 3.10 does, so a
    run on a newer Python (which cuts the fraction itself) still fails a step that does not cut or pad the fraction to six
    digits. The cases that hold a time of seven digits must give their result then too."""
    def reads_like_310(text):
        fraction = re.search(r"\.([0-9]+)", text)
        if fraction and len(fraction.group(1)) not in (3, 6):
            raise ValueError("Invalid isoformat string: " + repr(text))
        return REAL_FROMISOFORMAT(text)

    found = []
    shim = types.SimpleNamespace(datetime=types.SimpleNamespace(fromisoformat=reads_like_310))
    with mock.patch.object(report, "datetime", shim):
        for name in ("a-seven-digit-fraction-is-the-six-digit-time.json", "a-call-made-with-the-display-name-holds-the-cited-value.json"):
            case = dict(CASES)[name]
            output = report.evaluate(copy.deepcopy(case["input"]))
            found.extend((name + " read as Python 3.10 reads", problem) for problem in case_problems(output, case["expect"], case["input"]))
    return found


def fallback_problems():
    """The rules that no input reaches by itself: a bare NaN in a tool's arguments, a fixed text over Lite's limit. Each is
    made to happen by replacing the rule that feeds it, and the report must still be one that Lite accepts."""
    found = []
    clean = copy.deepcopy(CASE_INPUTS["clean-real.json"])
    blocked = copy.deepcopy(CASE_INPUTS["invented-number.json"])
    nan_input = copy.deepcopy(clean)
    nan_input["investigation"]["tool_data"][0]["input"]["limit"] = float("nan")
    expect_blocked = {"status": "ok", "continue": True, "verdict": "needs_person", "agent_text": False}
    runs = (
        ("a NaN in the input of a call", nan_input, None, None, {"status": "ok", "continue": True, "verdict": "real"}),
        ("a NaN that a rule hands to the evidence", clean, "tool_arguments", lambda call: {"hours_back": float("nan")}, expect_blocked),
        ("a fixed text of 5,000 characters", blocked, "fixed_text", lambda problems: "x" * 5000, expect_blocked),
    )
    for label, document, target, replacement, expect in runs:
        try:
            if target is None:
                output = report.evaluate(copy.deepcopy(document))
            else:
                with mock.patch.object(report, target, replacement):
                    output = report.evaluate(copy.deepcopy(document))
        except Exception as error:
            found.append((label, f"raised {type(error).__name__}"))
            continue
        found.extend((label, problem) for problem in case_problems(output, expect, document))
    return found


def all_problems():
    """Run every case and the crash and depth rules in this process. Return (check, problem) pairs."""
    found = []
    for name, case in CASES:
        try:
            output = report.evaluate(copy.deepcopy(case["input"]))
        except Exception as error:  # main stops on a crash, so a rule that crashes is caught, not passed
            found.append((name, f"raised {type(error).__name__}"))
            continue
        found.extend((name, problem) for problem in case_problems(output, case["expect"], case["input"]))
    found.extend(("a crash inside the step", problem) for problem in crash_problems())
    found.extend(("a nest the parser cannot read, or reads", problem) for problem in deep_problems())
    found.extend(fallback_problems())
    found.extend(python_310_problems())
    return found


# Planted defects. Each replaces one rule in report.py.

REAL = {name: getattr(report, name) for name in dir(report) if not name.startswith("_")}


def is_calls_all(tool_data, tool):
    return [entry for entry in tool_data if entry["tool"] == tool]


def calls_of_any_tool(tool_data, tool):
    return [entry for entry in tool_data if not entry.get("is_error", False)]


def first_call_whatever_it_gave(call):
    return dict(call.get("input", {}))


def one_entry_per_item(agent, tool_data, claim):
    """cited_evidence with one entry for each cited value, not one for each tool."""
    entries, missing = [], []
    for tool, field, value in agent["evidence"]:
        calls = report.worked_calls(tool_data, tool)
        if not calls or not report.pair_in_calls(field, value, calls):
            missing.append("a cited value is not in the data")
        entries.append(report.evidence_entry(tool, report.tool_arguments(calls[0]) if calls else {}, report.key_numbers_text([(field, value)]), "verified"))
    return entries, missing


def arguments_of_the_first_call(agent, tool_data, claim):
    """cited_evidence with the arguments of the first call of the tool, though a later call holds the value."""
    entries, missing = REAL["cited_evidence"](agent, tool_data, claim)
    for entry in entries:
        entry["arguments"] = REAL["tool_arguments"](REAL["worked_calls"](tool_data, entry["tool"])[0])
    return entries, missing


def server_but_not_window(call, run):
    if run is None:
        return False
    return str(call.get("input", {}).get("server_name", "")).strip().casefold() in run[0]


def run_of_the_server_name_alone(claim):
    """run_of with no display name, so that a call made with it is not for the run."""
    brief = claim.get("brief")
    if isinstance(brief, dict) and isinstance(brief.get("request"), dict):
        claim = {**claim, "brief": {**brief, "request": {key: value for key, value in brief["request"].items() if key != "display_name"}}}
    return REAL["run_of"](claim)


def call_of_any_time(call, run):
    """call_is_for_run with the hours of the window but not its end."""
    if run is None:
        return False
    servers, end, hours = run
    given = call.get("input", {})
    name = given.get("server_name")
    if not isinstance(name, str) or name.strip().casefold() not in servers:
        return False
    return call["tool"] in report.TOOLS_WITHOUT_WINDOW or given.get("hours_back") == hours


def value_under_any_field(field, value, calls):
    """pair_in_calls on the value alone."""
    key = REAL["leaf_key"](value)
    return key is not None and any(REAL["leaf_key"](leaf) == key for call in calls for leaf in REAL["scalar_leaves"](call.get("result")))


class DollarName:
    """A name pattern that matches with "^...$", so that a trailing newline passes, as the first version did."""

    def __init__(self, pattern):
        self.match = re.compile(pattern).match

    def fullmatch(self, text):
        return self.match(text)


def raw_pair_text(field, value):
    """pair_text as the first version wrote it: a text value as it is, with no quotes."""
    return f"{field}={json.dumps(value) if not isinstance(value, str) else value}"


def pair_text_with_a_bare_key(field, value):
    """pair_text as the first version wrote it: the key as it is, with no quotes."""
    return f"{field}={json.dumps(value, ensure_ascii=False)}"


def summary_stray_control_of_category_cc_only(agent):
    """summary_has_stray_control as the first version read it: a control character of category Cc only."""
    return any(unicodedata.category(c) == "Cc" and c not in "\n\r\t" for c in agent["summary"])


def has_control_character_of_category_cc_only(value):
    return isinstance(value, str) and any(unicodedata.category(c) == "Cc" for c in value)


def list_servers_needs_a_server_name(call, run):
    """call_is_for_run as the first version read it: a list_servers call counts only with a server_name."""
    if call["tool"] == "list_servers" and not call.get("input"):
        return False
    return REAL["call_is_for_run"](call, run)


def called_evidence_with_arguments(tool_data):
    """called_evidence with the input of the first call of each tool."""
    entries = REAL["called_evidence"](tool_data)
    for entry in entries:
        entry["arguments"] = dict(next(call for call in tool_data if call["tool"] == entry["tool"]).get("input", {}))
    return entries


def keep_the_whole_input(tool_input):
    return dict(tool_input) if isinstance(tool_input, dict) else {}


def agent_verdict_folded(agent):
    if agent is None or not agent["readable"]:
        return None
    word = agent["verdict"].lower() if isinstance(agent["verdict"], str) else agent["verdict"]
    return word if word in REAL["VERDICTS"] else None


def submit_in_sorted_order(*args):
    submit = REAL["submit_arguments"](*args)
    return {name: submit[name] for name in sorted(submit)}


def whole_integer_label(value):
    return json.dumps(value) if REAL["is_number"](value) else "a text or flag value"


def free_text_status(value):
    return repr(value)


def uncapped_key_numbers(pairs):
    return ", ".join(report.pair_text(*pair) for pair in pairs)


def leaking_called_evidence(tool_data):
    return [report.evidence_entry(entry["tool"], {}, "reports_returned=3", "inferred") for entry in tool_data]


def all_basis_verified(tool, arguments, key_numbers, basis):
    return {"tool": tool, "arguments": arguments, "key_numbers": key_numbers, "basis": "verified"}


def with_summary_of(text):
    return lambda problems: " ".join(problems) + " " + text


def submit_with(field, value):
    return lambda *args: {**REAL["submit_arguments"](*args), field: value}


def evidence_as_a_list(claim, verdict, root_cause, evidence, summary):
    submit = REAL["submit_arguments"](claim, verdict, root_cause, evidence, summary)
    submit["evidence"] = evidence
    return submit


def swapped_ids(claim, verdict, root_cause, evidence, summary):
    return REAL["submit_arguments"]({"request_id": claim["claim_id"], "claim_id": claim["request_id"]}, verdict, root_cause, evidence, summary)


def read_result_with_the_fix(result):
    """read_result with the proposed_fix text added to the summary."""
    read = REAL["read_result"](result)
    if read["readable"] and isinstance(result.get("proposed_fix"), dict):
        read["summary"] = read["summary"] + " " + str(result["proposed_fix"].get("what"))
    return read


def fail_open(status, reasons):
    return {"status": "ok", "continue": True, "submit": None, "reasons": list(reasons)}


def any_verdict_word(agent):
    return agent["verdict"] if agent is not None and agent["readable"] else None


def verdict_real_by_default(agent):
    return REAL["agent_verdict"](agent) or "real"


def read_ignoring(*, step=True, write_up=True, truncated=True):
    def read(inv, agent):
        return (
            inv is not None and agent is not None and agent["readable"]
            and (not step or inv["status"] == "ok")
            and (not write_up or agent["status"] == "ok")
            and (not truncated or inv.get("tool_data_truncated", False) is False)
        )
    return read


def check_passes(*, status=True, cont=True, unsupported=True, none_passes=False):
    def passed(check):
        if check is None:
            return none_passes
        return (
            (not status or check["status"] in ("ok", "empty"))
            and (not cont or check["continue"] is True)
            and (not unsupported or not check.get("unsupported", []))
        )
    return passed


def verdict_without(drop):
    """choose_verdict without one of its conditions."""
    def choose(gate_ok, read, unread, check_ok, cited_ok, agent_word):
        conditions = {"gate": gate_ok, "read": read, "unread": not unread, "check": check_ok, "cited": cited_ok}
        conditions.pop(drop)
        if all(conditions.values()) and agent_word is not None:
            return agent_word
        return "needs_person"
    return choose


def text_without(drop):
    """agent_text_allowed without one of its conditions."""
    def allowed(gate_ok, check_ok, data_whole, cited_ok, agrees=True):
        conditions = {"gate": gate_ok, "check": check_ok, "whole": data_whole, "cited": cited_ok, "agrees": agrees}
        conditions.pop(drop)
        return all(conditions.values())
    return allowed


def fits_up_to(limit, strip=True):
    return lambda agent: 0 < len(agent["summary"].strip() if strip else agent["summary"]) <= limit


def evidence_ok_without(*, missing=True, cites=True, fits=True, evidence=True):
    return lambda agent, found, evidence_fit=True: (
        agent is not None and agent["readable"]
        and (not missing or not found)
        and (not cites or bool(agent["evidence"]))
        and (not fits or REAL["write_up_fits"](agent))
        and (not evidence or evidence_fit)
    )


DEFECTS = [
    ("the gate is not read", "gate_passed", lambda gate: True),
    ("the gate passes on its status alone", "gate_passed", lambda gate: gate["status"] == "ok"),
    ("the gate passes on its continue alone", "gate_passed", lambda gate: gate["continue"] is True),
    ("an investigation always counts as read", "investigation_read", lambda inv, agent: True),
    ("the status of the investigation step is not read", "investigation_read", read_ignoring(step=False)),
    ("the status of the write-up is not read", "investigation_read", read_ignoring(write_up=False)),
    ("cut tool data counts as read", "investigation_read", read_ignoring(truncated=False)),
    ("a missing flag of cut data counts as read", "investigation_read", lambda inv, agent: (
        inv is not None and agent is not None and agent["readable"] and inv["status"] == "ok" and agent["status"] == "ok"
        and inv.get("tool_data_truncated", False) is False)),
    ("could_not_check is not read", "has_unread_parts", lambda agent: False),
    ("a number check always passes", "number_check_passed", lambda check: True),
    ("no number check output passes", "number_check_passed", check_passes(none_passes=True)),
    ("unsupported numbers are not read", "number_check_passed", check_passes(unsupported=False)),
    ("the continue of the number check is not read", "number_check_passed", check_passes(cont=False)),
    ("the status of the number check is not read", "number_check_passed", check_passes(status=False)),
    ("any verdict word is taken from the agent", "agent_verdict", any_verdict_word),
    ("no verdict becomes real", "agent_verdict", verdict_real_by_default),
    ("the verdict ignores the gate", "choose_verdict", verdict_without("gate")),
    ("the verdict ignores the read of the investigation", "choose_verdict", verdict_without("read")),
    ("the verdict ignores could_not_check", "choose_verdict", verdict_without("unread")),
    ("the verdict ignores the number check", "choose_verdict", verdict_without("check")),
    ("the verdict ignores the cited evidence", "choose_verdict", verdict_without("cited")),
    ("the agent's text always goes out", "agent_text_allowed", lambda gate_ok, check_ok, data_whole, cited_ok, agrees=True: True),
    ("the agent's text goes out when the gate did not pass", "agent_text_allowed", text_without("gate")),
    ("the agent's text goes out when the number check did not pass", "agent_text_allowed", text_without("check")),
    ("the agent's text goes out when the data was cut", "agent_text_allowed", text_without("whole")),
    ("the agent's text goes out when its evidence is not in the data", "agent_text_allowed", text_without("cited")),
    ("a cited value that is not in the data is allowed", "evidence_ok", evidence_ok_without(missing=False)),
    ("a write-up that cites nothing is allowed", "evidence_ok", evidence_ok_without(cites=False)),
    ("a summary over Lite's limit is allowed", "evidence_ok", evidence_ok_without(fits=False)),
    ("any summary fits", "write_up_fits", lambda agent: True),
    ("a summary of 4001 characters fits", "write_up_fits", fits_up_to(4001)),
    ("a summary of 4000 characters does not fit", "write_up_fits", fits_up_to(3999)),
    ("the summary is counted in code points", "write_up_fits", lambda agent: 0 < len(agent["summary"].strip()) <= 4000),
    ("the summary is not trimmed before it is counted", "write_up_fits", fits_up_to(4000, strip=False)),
    ("a flag equals the number 1", "leaf_key", lambda value: ("v", value) if isinstance(value, (bool, int, float, str)) else None),
    ("a failed call counts as data", "worked_calls", is_calls_all),
    ("a call of any tool counts as data for a tool", "worked_calls", calls_of_any_tool),
    ("a cited value always counts as found", "pair_in_calls", lambda field, value, calls: True),
    ("a cited value counts as found under any field", "pair_in_calls", value_under_any_field),
    ("the arguments are empty", "tool_arguments", lambda call: {}),
    ("the arguments are the whole input of the call", "tool_arguments", first_call_whatever_it_gave),
    ("the arguments are those of the first call of the tool, though another holds the value", "cited_evidence", arguments_of_the_first_call),
    ("a call for another server or window is data", "call_is_for_run", lambda call, run: True),
    ("a call for another window is data", "call_is_for_run", server_but_not_window),
    ("a call for another end of the window is data", "call_is_for_run", call_of_any_time),
    ("get_object_locking is a tool that needs a window", "TOOLS_WITHOUT_WINDOW", frozenset(("list_servers", "get_collection_health"))),
    ("a call made with the display name is not for the server", "run_of", run_of_the_server_name_alone),
    ("a write-up that says ok beside another step word keeps its text", "write_up_agrees", lambda inv, agent: True),
    ("the agent's text goes out when the write-up is overruled", "agent_text_allowed", text_without("agrees")),
    ("a report without the agent's text carries the input of each call", "called_evidence", called_evidence_with_arguments),
    ("the whole input of a call is repeated", "allowed_arguments", keep_the_whole_input),
    ("any value of an argument is repeated", "argument_value_ok", lambda value: True),
    ("a text argument has no length limit", "argument_value_ok", lambda value: isinstance(value, (bool, int, float)) or (isinstance(value, str) and report.ARGUMENT_TEXT.fullmatch(value) is not None)),
    ("a number argument has no shape", "argument_value_ok", lambda value: isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= 128 and report.ARGUMENT_TEXT.fullmatch(value) is not None)),
    ("evidence over Lite's limits is allowed", "evidence_fits", lambda entries: True),
    ("the size of the evidence is not counted", "evidence_fits", lambda entries: len(entries) <= 50),
    ("an evidence text is not counted in UTF-16 units", "utf16_len", len),
    ("the evidence is not a report that is refused when it has a NaN", "evidence_fits", lambda entries: len(json.dumps(entries)) <= 32768),
    ("a long number is written in full", "value_label", whole_integer_label),
    ("a fixed text is never shortened", "fit_fixed_text", lambda text: text),
    ("the status of the write-up is repeated", "status_kind", free_text_status),
    ("the verdict of the agent is repeated", "kind_of", repr),
    ("any tool of the agent is named", "tool_label", lambda tool, known: tool),
    ("a tool is named by its shape alone", "tool_label", lambda tool, known: tool if report.TOOL_NAME.fullmatch(tool) else "x"),
    ("any field of the agent is named", "field_label", lambda field, calls: field),
    ("a field is named by its shape alone", "field_label", lambda field, calls: field if report.FIELD_NAME.fullmatch(field) else "x"),
    ("a part is named by its shape alone", "part_label", lambda part, known: part if report.TOOL_NAME.fullmatch(part) else "x"),
    ("a tool name may end in a newline", "TOOL_NAME", DollarName(r"^[a-z][a-z0-9_]{0,63}$")),
    ("a field name may end in a newline", "FIELD_NAME", DollarName(r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")),
    ("a number may end in a newline", "NUMBER_TOKEN", DollarName(r"^[0-9A-Za-z+\-.,:/%]{1,40}$")),
    ("a number may hold spaces", "NUMBER_TOKEN", re.compile(r"[0-9A-Za-z+\-.,:/% ]{1,40}")),
    ("the verdict is read in lower case", "agent_verdict", agent_verdict_folded),
    ("the arguments are sorted", "submit_arguments", submit_in_sorted_order),
    ("one entry for each cited value", "cited_evidence", one_entry_per_item),
    ("key_numbers has no limit", "key_numbers_text", uncapped_key_numbers),
    ("the limit of a value is 1500 characters", "MAX_EVIDENCE_VALUE_CHARS", 1500),
    ("every entry has the basis verified", "evidence_entry", all_basis_verified),
    ("a part that was not read is not listed", "unread_evidence", lambda unread, tool_data: []),
    ("the name of a part is the agent's text", "part_label", lambda part, known: part),
    ("an entry that was not checked carries the agent's number", "called_evidence", leaking_called_evidence),
    ("the fixed text holds the agent's summary", "fixed_text", with_summary_of("There were 3 blocked process reports in the hour. FIX-SENTINEL NOTE-SENTINEL")),
    ("the closing sentence holds an apostrophe, which maskLiterals reads as a literal (#214)", "CLOSING", "None of the agent's text is sent. A person must look at this request."),
    ("the numbers that were not found are not named", "number_label", lambda number: "a number"),
    ("a number in an odd form is copied into the text", "number_label", lambda number: number),
    ("every number that was not found is named", "named", lambda items, label: ", ".join(label(item) for item in items)),
    ("every unread part is listed in the evidence", "MAX_UNREAD_ENTRIES", 100),
    ("a proposed_note is sent", "submit_arguments", submit_with("proposed_note", "x")),
    ("action_proposals are sent", "submit_arguments", submit_with("action_proposals", "[]")),
    ("links are sent", "submit_arguments", submit_with("links", "[]")),
    ("queries_run is sent", "submit_arguments", submit_with("queries_run", "[]")),
    ("follow_up_at is sent", "submit_arguments", submit_with("follow_up_at", "2030-01-01T00:00:00Z")),
    ("family_of is sent", "submit_arguments", submit_with("family_of", "11111111-2222-3333-4444-555555555555")),
    ("the evidence is a list, not the text of one", "submit_arguments", evidence_as_a_list),
    ("the report format is 2", "REPORT_FORMAT", 2),
    ("the request and the claim ids are swapped", "submit_arguments", swapped_ids),
    ("a proposed_fix is added to the summary", "read_result", read_result_with_the_fix),
    ("a step that cannot read its input lets the report through", "failure_document", fail_open),
    ("a nest deeper than the limit is read", "nested_deeper_than", lambda value, limit: False),
    ("an input that the answer repeats is data for a cited value", "answer_of", lambda call: call.get("result")),
    ("a GUID may end in a newline", "GUID", DollarName(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")),
    ("a cited text is written with no quotes", "pair_text", raw_pair_text),
    ("a cited text may hold a control character", "has_control_character", lambda value: False),
    ("a list_servers call with no arguments is not data", "call_is_for_run", list_servers_needs_a_server_name),
    ("a summary may hold any control character", "summary_has_stray_control", lambda agent: False),
    ("a summary may hold a format or separator character", "summary_has_stray_control", summary_stray_control_of_category_cc_only),
    ("a cited text may hold a format or separator character", "has_control_character", has_control_character_of_category_cc_only),
    ("a cited key is written with no quotes", "pair_text", pair_text_with_a_bare_key),
]


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_every_case_gives_its_expected_result(self):
        for name, case in CASES:
            with self.subTest(case=name):
                output = report.evaluate(copy.deepcopy(case["input"]))
                self.assertEqual(case_problems(output, case["expect"], case["input"]), [])

    def test_the_step_changes_nothing_in_its_input_and_answers_the_same_twice(self):
        for name, case in CASES:
            with self.subTest(case=name):
                before = copy.deepcopy(case["input"])
                document = copy.deepcopy(before)
                first = report.evaluate(document)
                self.assertEqual(document, before)
                self.assertEqual(report.evaluate(copy.deepcopy(before)), first)

    def test_a_clean_run_is_the_only_way_to_a_verdict_of_the_agent(self):
        # Across the cases: every submit that keeps a verdict other than needs_person has the agent's text, and a
        # case whose reasons name a problem has needs_person.
        for name, case in CASES:
            output = report.evaluate(copy.deepcopy(case["input"]))
            if output["status"] != "ok":
                continue
            kept = output["submit"]["verdict"] != "needs_person"
            clean = output["reasons"] == [f"every part was read and checked: the verdict of the agent, {output['submit']['verdict']}, is kept"]
            with self.subTest(case=name):
                self.assertEqual(kept, clean and output["submit"]["verdict"] != "needs_person")

    def test_no_fixed_text_the_step_sends_holds_an_apostrophe(self):
        # The composed submit of every case, not a list of the sentences in report.py: a sentence built from a status
        # word or a number is checked as it goes out. A rule that fires beside a clean gate and number check (the agent
        # gave no verdict, the write-up did not say every part was read) is composed but not sent, because the agent's
        # text goes out instead, so each case is run twice: as it is, and with the agent's text refused, which sends every
        # sentence that the case composes.
        fixed = 0
        for name, case in CASES:
            for refused in (False, True):
                with mock.patch.object(report, "agent_text_allowed", (lambda *args, **kwargs: False) if refused else REAL["agent_text_allowed"]):
                    submit = report.evaluate(copy.deepcopy(case["input"])).get("submit")
                if submit is None:
                    continue
                if not refused and summary_is_the_agents(submit, case["input"]):
                    # The summary is the agent's text and may hold any character, but the entries of the evidence that the
                    # step wrote itself (the status of a part not read, of the gate, of the investigation) are fixed text
                    # that goes out beside it (#123, PR 219).
                    with self.subTest(case=name, part="fixed entries of the evidence"):
                        problems = fixed_evidence_problems(submit)
                        self.assertEqual(problems, [])
                    continue
                fixed += 1
                with self.subTest(case=name, agent_text_refused=refused):
                    self.assertEqual(apostrophe_problems(submit), [])
                    self.assertEqual(false_claim_problems(submit), [])
        self.assertGreater(fixed, 100, "too few cases send the fixed text for this test to mean anything")
        # The check itself: it finds the two wordings that said none of the text is sent, and not the closing sentence.
        for old in ("None of the agent" + chr(0x2019) + "s text is sent.", "None of the text the agent wrote is sent.", "Nothing the agent wrote is sent.",
                    "No summary is sent."):
            self.assertEqual(len(false_claim_problems({"root_cause": "Could not check. " + old, "summary": "x"})), 1, old)
        self.assertEqual(false_claim_problems({"root_cause": report.CLOSING, "summary": report.CLOSING}), [])
        # The check of the evidence: it finds an apostrophe in an entry that the step wrote, and not in a cited value.
        entry = {"tool": "investigation-step", "arguments": {}, "key_numbers": "status=agent" + chr(0x2019) + "s", "basis": "inferred"}
        self.assertEqual(len(fixed_evidence_problems({"evidence": json.dumps([entry])})), 1)
        self.assertEqual(fixed_evidence_problems({"evidence": json.dumps([dict(entry, tool="x", basis="verified")])}), [])
        for text in (report.CLOSING, report.SHORT_FIXED_TEXT, report.NO_PARTS_TEXT, report.GENERIC_PART, report.GENERIC_TOOL, report.GENERIC_FIELD):
            self.assertFalse(any(mark in text for mark in APOSTROPHES), text)

    def test_a_crash_inside_the_step_makes_no_report(self):
        self.assertEqual(crash_problems(), [])

    def test_a_nest_the_parser_cannot_read_or_reads_makes_no_report(self):
        self.assertEqual(deep_problems(), [])


class PlantedDefectTests(unittest.TestCase):
    def test_there_are_one_hundred_and_seven_planted_defects(self):
        self.assertEqual(len(DEFECTS), 107)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_names_a_part_of_report_py(self):
        for description, target, _ in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(report, target), target)

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(report, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class EchoRuleParityTests(unittest.TestCase):
    """report.py holds a copy of the echo rule of engines/morning-check/check_input.py, because a component never imports an
    engine (CONTRIBUTING.md, rule 1). This test imports both and fails when they decide differently, as the test of
    components/workflow-spec does for REPORT_WORKFLOWS."""

    PAIRS = [
        (1, 1), (1, 2), (True, 1), (1, True), (False, 0), (True, True), (None, None), (None, 0),
        (24, "24"), ("24", 24), (24, "24.0"), (24.0, 24), (24, 24.5), ("24", "24.0"), ("37", "37h"), ("37", "37 h"),
        (37, "37h"), ("37h", 37), ("37", "37  h"), ("37", "h37"), ("1.5", "1.5 hours"), (1.5, "1.5hours"), ("1e3", 1000),
        ("1e3", "1e3s"), ("+5", 5), ("-5", "5"), (" 7 ", 7), ("7", " 7 "), ("7.", 7), ("", ""), ("", 0), ("abc", "abc"),
        ("abc", "abd"),
        # the unit rule reads from the start of the stripped text: a padded 37h is 37, a37h and 37h37 are not
        ("37", " 37h "), (" 37h ", 37), (37, "37h "), ("37", "a37h"), ("a37h", 37), ("37", " a37h"), ("37", "37h37"), (37, "x 37h"),
        (9007199254740993, 9007199254740992), (9007199254740993, "9007199254740993"),
        ("9007199254740993", "9007199254740992"), (9007199254740993.0, 9007199254740992), (float("inf"), "inf"),
        (float("nan"), float("nan")), ([1], [1]), ({"a": 1}, {"a": 1}), ([1], 1), ("db1", "DB1"), ("db1", "db1"),
    ]

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "engines", "morning-check"))
        import check_input  # noqa: E402
        cls.engine = check_input

    def test_the_two_read_every_pair_of_values_the_same_way(self):
        for left, right in self.PAIRS:
            with self.subTest(left=left, right=right):
                self.assertEqual(report.same_input_value(left, right), self.engine.same_input_value(left, right))

    def test_the_two_leave_the_same_keys_of_a_result(self):
        for left, right in self.PAIRS:
            result = {"echo": right, "other": right, "fixed": "x"}
            given = {"echo": left, "server_name": "s"}
            with self.subTest(left=left, right=right):
                self.assertEqual(report.without_echoed_inputs(result, given), self.engine.without_echoed_inputs(result, given))
        for result, given in (([1], {"a": 1}), ({"a": 1}, [1]), ("a", {"a": 1}), ({"a": {"b": 1}}, {"a": {"b": 1}}), ({}, {}), (None, None),
                              # a given that is not a dict leaves the result as it is, even when it holds the key (a list, a text)
                              ({"a": 1}, ["a"]), ({"a": 1}, "a"), ({"a": 1}, None), ({"a": 1}, 1)):
            with self.subTest(result=result, given=given):
                self.assertEqual(report.without_echoed_inputs(result, given), self.engine.without_echoed_inputs(result, given))

    def test_the_two_have_the_same_rule_for_a_unit_of_letters(self):
        self.assertEqual(report.NUMBER_WITH_UNIT.pattern, self.engine.NUMBER_WITH_UNIT.pattern)


class CommandLineTests(unittest.TestCase):
    def run_report(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, REPORT, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def test_a_clean_run_exits_0_with_a_submit(self):
        code, output = self.run_report(stdin=json.dumps(CASE_INPUTS["clean-real.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["status"], output["submit"]["verdict"]), (0, True, "ok", "real"))

    def test_a_needs_person_report_exits_0_because_it_is_still_submitted(self):
        code, output = self.run_report(stdin=json.dumps(CASE_INPUTS["invented-number.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["submit"]["verdict"]), (0, True, "needs_person"))

    def test_bad_input_exits_1_with_no_submit(self):
        code, output = self.run_report(stdin=json.dumps(CASE_INPUTS["missing-gate.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["status"], output["submit"]), (1, False, "precondition", None))

    def test_text_that_is_not_json_stops_with_json_output(self):
        code, output = self.run_report(stdin=b"this is not json")
        self.assertEqual((code, output["continue"], output["status"], output["submit"]), (1, False, "precondition", None))

    def test_input_nested_too_deeply_stops_with_precondition(self):
        code, output = self.run_report(stdin=b"[" * 200000)
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_missing_input_file_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_report(os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_two_file_names_stop(self):
        code, output = self.run_report("a.json", "b.json")
        self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "run.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(CASE_INPUTS["clean-real.json"], indent=2))
            code, output = self.run_report(path)
        self.assertEqual((code, output["status"]), (0, "ok"))


if __name__ == "__main__":
    unittest.main()
