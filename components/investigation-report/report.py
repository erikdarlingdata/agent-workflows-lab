"""investigation-report: make the arguments of Lite's submit_investigation_report from
the claim, the collection health gate, the investigation and the number check, and
say "needs_person" whenever any part was not read or not checked.

usage: python report.py [input.json]

With no file named, the step reads its input from standard input. It writes one JSON
document to standard output. The exit code is 0 when that document says
"continue": true (a report is ready to submit) and 1 otherwise. README.md holds the
contract.

The step changes nothing and calls nothing. Each rule is a small function, so that
the test can plant a defect in one rule and prove that the cases catch it.
"""
import json
import re
import sys

STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
INVESTIGATION_STATUS_WORDS = ("ok", "unavailable", "not_collected", "precondition", "error")
TOOL_STATUS_WORDS = ("unavailable", "not_collected", "precondition", "error", "invalid", "refused", "not_called")
VERDICTS = ("real", "false_positive", "needs_person")
INPUT_FIELDS = ("claim", "gate", "investigation", "number_check")

# The limits of submit_investigation_report in Lite (InvestigationToolCore: MaxSummaryChars, MaxRootCauseChars,
# MaxEvidenceItems and MaxEvidenceValueChars). Lite refuses a report over a limit and never cuts it, so this step
# never sends a text over one.
MAX_SUMMARY_CHARS = 4000
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_VALUE_CHARS = 1000
REPORT_FORMAT = 1

# The one outcome word of a stop (#126 ruling R1). A report that is ready, needs_person or not, has no outcome.
STOP_OUTCOME = "report_not_made"

# The most parts, and the most numbers, that one fixed text or one evidence list names. The rest are counted.
MAX_NAMED = 10
MAX_UNREAD_ENTRIES = 20

# Input nested deeper than this, in arrays and objects, is not read. The step runner keeps the results of a tool at 100
# levels or fewer, and the input adds a few levels around them.
MAX_DEPTH = 120
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"

GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Text of the agent goes into a fixed text only in these shapes: a bare tool name, a field name, a number as the
# number check wrote it.
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")
NUMBER_TOKEN = re.compile(r"^[0-9A-Za-z+\-.,:/% ]{1,40}$")

CLOSING = "None of the agent's text is sent. A person must look at this request."


class InputProblem(Exception):
    """One value in the input is not valid."""


def shown(value):
    """A short form of an input value for a message."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def nested_deeper_than(value, limit):
    """True when the arrays and objects in value nest more than limit levels deep. It keeps a list of the values still
    to visit and never recurses, so it gives one answer at any depth that a parser reads."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def failure_document(status, reasons):
    """The output when the step made no report: the input was not valid, or the step failed. Nothing is submitted."""
    return {"status": status, "continue": False, "outcome": STOP_OUTCOME, "submit": None, "reasons": list(reasons)}


# ---- Reading the input

def read_claim(doc, problems):
    claim = doc.get("claim")
    if not isinstance(claim, dict):
        problems.append("claim is missing or not an object: give the answer of claim_investigation_request")
        return None
    if claim.get("status") != "claimed":
        problems.append(f"claim.status is {shown(claim.get('status'))}, expected 'claimed'")
    for field in ("request_id", "claim_id"):
        value = claim.get(field)
        if not isinstance(value, str) or not GUID.match(value):
            problems.append(f"claim.{field} is not a GUID: {shown(value)}")
    return claim


def read_status(holder, name, words, problems):
    value = holder.get("status")
    if value not in words:
        problems.append(f"{name}.status is {shown(value)}, expected one of {', '.join(words)}")
    return value


def read_gate(doc, problems):
    gate = doc.get("gate")
    if not isinstance(gate, dict):
        problems.append("gate is missing or not an object: give the output of collection-health-gate")
        return None
    read_status(gate, "gate", STATUS_WORDS, problems)
    if not isinstance(gate.get("continue"), bool):
        problems.append(f"gate.continue is not true or false: {shown(gate.get('continue'))}")
    return gate


def read_number_check(doc, problems):
    check = doc.get("number_check")
    if check is None:
        return None
    if not isinstance(check, dict):
        problems.append("number_check is not an object or null: give the output of number-check")
        return None
    read_status(check, "number_check", STATUS_WORDS, problems)
    if not isinstance(check.get("continue"), bool):
        problems.append(f"number_check.continue is not true or false: {shown(check.get('continue'))}")
    unsupported = check.get("unsupported", [])
    if not isinstance(unsupported, list):
        problems.append("number_check.unsupported is not a list")
    else:
        for index, entry in enumerate(unsupported):
            if not isinstance(entry, dict) or not isinstance(entry.get("number"), str):
                problems.append(f"number_check.unsupported[{index}] has no number as text")
    return check


def read_investigation(doc, problems):
    inv = doc.get("investigation")
    if inv is None:
        return None
    if not isinstance(inv, dict):
        problems.append("investigation is not an object or null: give the output of the investigation step")
        return None
    read_status(inv, "investigation", INVESTIGATION_STATUS_WORDS, problems)
    if "result" in inv and inv["result"] is not None and not isinstance(inv["result"], dict):
        problems.append("investigation.result is not an object or null")
    if not isinstance(inv.get("tool_data_truncated", False), bool):
        problems.append("investigation.tool_data_truncated is not true or false")
    data = inv.get("tool_data", [])
    if not isinstance(data, list):
        problems.append("investigation.tool_data is not a list")
        return inv
    for index, entry in enumerate(data):
        where = f"investigation.tool_data[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where} is not an object")
            continue
        if not isinstance(entry.get("tool"), str) or not entry["tool"]:
            problems.append(f"{where}.tool is not text")
        if not isinstance(entry.get("input", {}), dict):
            problems.append(f"{where}.input is not an object")
        if not isinstance(entry.get("is_error", False), bool):
            problems.append(f"{where}.is_error is not true or false")
    return inv


def read_result(result):
    """What the agent wrote, read defensively: it is text from a model, and the step never trusts its shape. Returns a
    dict with 'readable' and, when it is not, 'why'."""
    if not isinstance(result, dict):
        return {"readable": False, "why": "the investigation gave no write-up"}
    summary = result.get("summary")
    if not isinstance(summary, str):
        return {"readable": False, "why": "the write-up has no summary text"}
    cited = []
    evidence = result.get("evidence", [])
    if not isinstance(evidence, list):
        return {"readable": False, "why": "the evidence is not a list"}
    for item in evidence:
        if not (isinstance(item, dict) and isinstance(item.get("tool"), str) and isinstance(item.get("field"), str)
                and isinstance(item.get("value"), (str, int, float, bool))):
            return {"readable": False, "why": "an evidence item is not a tool, a field and a value"}
        cited.append((item["tool"], item["field"], item["value"]))
    unread = []
    could_not_check = result.get("could_not_check", [])
    if not isinstance(could_not_check, list):
        return {"readable": False, "why": "could_not_check is not a list"}
    for item in could_not_check:
        if not (isinstance(item, dict) and isinstance(item.get("part"), str) and item.get("tool_status") in TOOL_STATUS_WORDS):
            return {"readable": False, "why": "a could_not_check item is not a part and a status word"}
        unread.append((item["part"], item["tool_status"]))
    return {
        "readable": True,
        "status": result.get("status"),
        "summary": summary,
        "verdict": result.get("verdict"),
        "evidence": cited,
        "unread": unread,
    }


# ---- The rules

def gate_passed(gate):
    """The gate passed when its status is ok and it says to continue."""
    return gate["status"] == "ok" and gate["continue"] is True


def investigation_read(inv, agent):
    """Every part the investigation needed was read: the step and its write-up both say ok, and the data is whole."""
    return (
        inv is not None
        and inv["status"] == "ok"
        and agent is not None
        and agent["readable"]
        and agent["status"] == "ok"
        and inv.get("tool_data_truncated", False) is False
    )


def has_unread_parts(agent):
    """The write-up lists a part that was not read."""
    return agent is not None and agent["readable"] and len(agent["unread"]) > 0


def number_check_passed(check):
    """The number check ran, found every number, and says to continue. No check is a check that did not pass."""
    return (
        check is not None
        and check["status"] in ("ok", "empty")
        and check["continue"] is True
        and not check.get("unsupported", [])
    )


def agent_verdict(agent):
    """The verdict of the agent, or None when no verdict came back."""
    if agent is None or not agent["readable"]:
        return None
    return agent["verdict"] if agent["verdict"] in VERDICTS else None


def write_up_fits(agent):
    """The summary has text, and is short enough for Lite, which refuses a long one and never cuts it."""
    text = agent["summary"].strip()
    return 0 < len(text) <= MAX_SUMMARY_CHARS


def scalar_leaves(value):
    """Every number, string and flag inside value, found without recursion."""
    stack = [value]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        else:
            yield value


def leaf_key(value):
    if isinstance(value, bool):
        return ("b", value)
    if is_number(value):
        return ("n", value)
    if isinstance(value, str):
        return ("s", value)
    return None


def worked_calls(tool_data, tool):
    """The calls of one tool that gave an answer, in order."""
    return [entry for entry in tool_data if entry["tool"] == tool and not entry.get("is_error", False)]


def value_in_calls(value, calls):
    """The value is, exactly, a number, text or flag in the result of one of the calls."""
    key = leaf_key(value)
    if key is None:
        return False
    return any(leaf_key(leaf) == key for call in calls for leaf in scalar_leaves(call.get("result")))


def tool_arguments(tool_data, tool):
    """The arguments of the first call of the tool that gave an answer, else of its first call, from tool_data."""
    calls = worked_calls(tool_data, tool) or [entry for entry in tool_data if entry["tool"] == tool]
    return dict(calls[0].get("input", {})) if calls else {}


def pair_text(field, value):
    text = json.dumps(value) if not isinstance(value, str) else value
    return f"{field}={text}"


def key_numbers_text(pairs):
    """field=value pairs, joined with commas, within the limit of one text in the evidence of Lite. A pair that does not
    fit is counted, never cut."""
    shown_pairs = []
    size = 0
    for index, pair in enumerate(pairs):
        text = pair_text(*pair)
        room = size + len(text) + (2 if shown_pairs else 0)
        if room > MAX_EVIDENCE_VALUE_CHARS - 40:
            return ", ".join(shown_pairs + [f"... ({len(pairs) - index} more not shown)"])
        shown_pairs.append(text)
        size = room
    return ", ".join(shown_pairs)


def evidence_entry(tool, arguments, key_numbers, basis):
    return {"tool": tool, "arguments": arguments, "key_numbers": key_numbers, "basis": basis}


def cited_evidence(agent, tool_data):
    """One entry for each tool the agent cited, with its arguments from tool_data and its field=value pairs, basis
    verified. Returns (entries, missing): missing names each cited value that is not in the answers of the calls of its
    tool, and each cited tool that has no call that worked."""
    order = []
    pairs = {}
    for tool, field, value in agent["evidence"]:
        if tool not in pairs:
            order.append(tool)
            pairs[tool] = []
        pairs[tool].append((field, value))
    entries = []
    missing = []
    for tool in order:
        calls = worked_calls(tool_data, tool)
        if not calls:
            missing.append(f"{tool_label(tool)} was cited and has no call that gave an answer")
        else:
            for field, value in pairs[tool]:
                if not value_in_calls(value, calls):
                    missing.append(f"a value of {field_label(field)} from {tool_label(tool)} is not in its answers: {value_label(value)}")
        entries.append(evidence_entry(tool, tool_arguments(tool_data, tool), key_numbers_text(pairs[tool]), "verified"))
    return entries, missing


def called_evidence(tool_data):
    """One entry for each tool that was called, from tool_data alone: nothing the agent wrote. Used when the write-up was
    not checked, so no number of the agent is in it."""
    order = []
    for entry in tool_data:
        if entry["tool"] not in order:
            order.append(entry["tool"])
    return [
        evidence_entry(
            tool, tool_arguments(tool_data, tool),
            "not checked" if worked_calls(tool_data, tool) else "status=error", "inferred",
        )
        for tool in order
    ]


def unread_evidence(unread):
    """One entry for each part that was not read, with its status word. The name of a part is the agent's text, so it
    goes in only when it is a bare tool name."""
    return [
        evidence_entry(part_label(part), {}, f"status={word}", "inferred")
        for part, word in unread[:MAX_UNREAD_ENTRIES]
    ]


def tool_label(tool):
    return tool if TOOL_NAME.match(tool) else "a tool with an unreadable name"


def field_label(field):
    return field if FIELD_NAME.match(field) else "a field with an unreadable name"


def value_label(value):
    return json.dumps(value) if is_number(value) else "a text or flag value"


def part_label(part):
    return part if TOOL_NAME.match(part) else "a part with an unreadable name"


def number_label(number):
    return " ".join(number.split()) if NUMBER_TOKEN.match(number) else "a number in a form that cannot be shown"


def named(items, label):
    """The first MAX_NAMED items, comma separated, and a count of the rest."""
    text = ", ".join(label(item) for item in items[:MAX_NAMED])
    if len(items) > MAX_NAMED:
        text += f" and {len(items) - MAX_NAMED} more"
    return text


def evidence_ok(agent, missing):
    """The write-up cites evidence, every cited value is in the data of its tool (missing is empty), and the text fits
    Lite. A cited value that is not in the data is a number that the number check did not look at and could not vouch for."""
    return agent is not None and agent["readable"] and not missing and bool(agent["evidence"]) and write_up_fits(agent)


def agent_text_allowed(gate_ok, check_ok, data_whole, cited_ok):
    """The agent's text goes out only when the number check passed against the whole data, the gate passed, and the
    evidence it cites is in that data."""
    return gate_ok and check_ok and data_whole and cited_ok


def choose_verdict(gate_ok, read, unread, check_ok, cited_ok, agent_word):
    """needs_person unless every part was read and checked and a verdict came back, then the agent's verdict."""
    if gate_ok and read and not unread and check_ok and cited_ok and agent_word is not None:
        return agent_word
    return "needs_person"


def fixed_text(problems):
    """The text that replaces the agent's: what was wrong, and the numbers that were not found. Each sentence is made by
    this step from words that it holds, from status words and from shapes it checked."""
    return " ".join(["Could not check."] + problems + [CLOSING])


def submit_arguments(claim, verdict, root_cause, evidence, summary):
    """The seven arguments that this step sends, and nothing else. proposed_note, action_proposals, links, family_of,
    queries_run and follow_up_at are left out on purpose, and a proposed_fix is never sent."""
    return {
        "request_id": claim["request_id"],
        "claim_id": claim["claim_id"],
        "report_format": REPORT_FORMAT,
        "verdict": verdict,
        "root_cause": root_cause,
        # Lite takes evidence as the text of a JSON array.
        "evidence": json.dumps(evidence, separators=(",", ":")),
        "summary": summary,
    }


# ---- The report

def evaluate(doc):
    """Return the output document for one input document."""
    if not isinstance(doc, dict):
        return failure_document("precondition", ["the input is not a JSON object"])
    problems = [f"unknown field {shown(name)}: the fields are {', '.join(INPUT_FIELDS)}" for name in doc if name not in INPUT_FIELDS]
    claim = read_claim(doc, problems)
    gate = read_gate(doc, problems)
    check = read_number_check(doc, problems)
    inv = read_investigation(doc, problems)
    if problems:
        return failure_document("precondition", problems)

    agent = read_result(inv.get("result")) if inv is not None else None
    tool_data = inv.get("tool_data", []) if inv is not None else []
    gate_ok = gate_passed(gate)
    check_ok = number_check_passed(check)
    reasons = []
    texts = []

    if not gate_ok:
        reasons.append(f"the gate did not pass: status {gate['status']}")
        texts.append(f"The collection health gate did not pass (status {gate['status']}), so the data was not known to be whole.")
    if inv is None:
        reasons.append("the investigation did not run")
        texts.append("The investigation did not run.")
    else:
        if inv["status"] != "ok":
            reasons.append(f"the investigation status is {inv['status']}, not ok")
            texts.append(f"The investigation did not finish (status {inv['status']}).")
        elif agent is not None and not agent["readable"]:
            reasons.append(f"the investigation answer is not readable: {agent['why']}")
            texts.append("The answer of the investigation could not be read.")
        elif agent is not None and agent["status"] != "ok":
            reasons.append(f"the write-up status is {shown(agent['status'])}, not ok")
            texts.append("The write-up of the investigation did not say that every part was read.")
        if inv.get("tool_data_truncated", False) is not False:
            reasons.append("the data of the calls was cut, so the write-up cannot be checked against it")
            texts.append("The data of the calls was cut, so the write-up could not be checked against it.")
        if has_unread_parts(agent):
            names = named(agent["unread"], lambda item: f"{part_label(item[0])} ({item[1]})")
            reasons.append(f"could_not_check has {len(agent['unread'])} part(s)")
            texts.append(f"These parts were not read: {names}.")

    if check is None:
        if inv is not None:
            reasons.append("the number check did not run")
            texts.append("The number check did not run.")
    elif not check_ok:
        unsupported = check.get("unsupported", [])
        if unsupported:
            reasons.append(f"the number check stopped the write-up: {len(unsupported)} number(s) not in the data")
            texts.append("The number check stopped the write-up. The numbers it could not find: "
                         + named([entry["number"] for entry in unsupported], number_label) + ".")
        else:
            reasons.append(f"the number check did not pass: status {check['status']}")
            texts.append(f"The number check did not pass (status {check['status']}).")

    # The agent's cited values are its text, so they are read only where its text could go out: the gate passed and the
    # number check passed.
    missing = []
    entries = []
    if agent is not None and agent["readable"] and check_ok and gate_ok:
        entries, missing = cited_evidence(agent, tool_data)
        if missing:
            reasons.append(f"{len(missing)} cited value(s) or tool(s) not in the data of the calls")
            texts.append("Evidence the agent cited could not be found in the answers of the calls: "
                         + "; ".join(missing[:MAX_NAMED]) + (f"; and {len(missing) - MAX_NAMED} more" if len(missing) > MAX_NAMED else "") + ".")
        elif not agent["evidence"]:
            reasons.append("the write-up cites no evidence")
            texts.append("The write-up cites no evidence.")
        elif not write_up_fits(agent):
            reasons.append(f"the summary is empty or longer than the {MAX_SUMMARY_CHARS} characters that Lite accepts")
            texts.append(f"The write-up is empty or longer than the {MAX_SUMMARY_CHARS} characters that Lite accepts.")
    data_whole = inv is not None and inv.get("tool_data_truncated", False) is False
    cited_ok = evidence_ok(agent, missing)
    text_ok = agent_text_allowed(gate_ok, check_ok, data_whole, cited_ok)
    if not text_ok:
        entries = called_evidence(tool_data)

    verdict_word = agent_verdict(agent)
    if agent is not None and agent["readable"] and verdict_word is None:
        reasons.append("no verdict came back" if agent["verdict"] is None else f"the verdict {shown(agent['verdict'])} is not real, false_positive or needs_person")
        texts.append("The agent gave no verdict.")

    verdict = choose_verdict(gate_ok, investigation_read(inv, agent), has_unread_parts(agent), check_ok, cited_ok, verdict_word)
    if not reasons:  # no rule above fired, so the agent's verdict is the one that goes out
        reasons.append(f"every part was read and checked: the verdict of the agent, {verdict}, is kept")

    if not gate_ok:
        entries = [evidence_entry("collection-health-gate", {}, f"status={gate['status']}", "verified")] + entries
    entries = entries + (unread_evidence(agent["unread"]) if agent is not None and agent["readable"] else [])
    if not entries:
        entries = [evidence_entry("investigation-step", {}, "status=" + (inv["status"] if inv is not None else "not_run"), "inferred")]
    entries = entries[:MAX_EVIDENCE_ITEMS]

    if text_ok:
        summary = agent["summary"].strip()
        root_cause = summary
    else:
        summary = root_cause = fixed_text(texts or ["The report could not be made from the parts."])
    submit = submit_arguments(claim, verdict, root_cause, entries, summary)
    return {"status": "ok", "continue": True, "outcome": None, "submit": submit, "reasons": reasons}


def parser_failure(error):
    """The reason for text that json.loads refused."""
    if isinstance(error, RecursionError):
        return TOO_DEEP
    return f"the input is not JSON: {error}"


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def main(argv=None, stdin=None, stdout=None):
    """Run the step. Every failure, including a failure of the step, makes no report."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if len(argv) > 2:
            output = failure_document("precondition", ["usage: python report.py [input.json]"])
        else:
            if len(argv) == 2:
                with open(argv[1], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            try:
                doc = json.loads(decode(data))
            except (ValueError, RecursionError) as error:
                output = failure_document("precondition", [parser_failure(error)])
            else:
                output = failure_document("precondition", [TOO_DEEP]) if nested_deeper_than(doc, MAX_DEPTH) else evaluate(doc)
    except OSError as error:
        output = failure_document("precondition", [f"cannot read the input: {error.strerror}"])
    except Exception as error:
        output = failure_document("error", [f"the step failed: {type(error).__name__}: {error}"])
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["continue"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
