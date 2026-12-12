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
import datetime
import json
import math
import re
import sys
import unicodedata

STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
INVESTIGATION_STATUS_WORDS = ("ok", "unavailable", "not_collected", "precondition", "error")
TOOL_STATUS_WORDS = ("unavailable", "not_collected", "precondition", "error", "invalid", "refused", "not_called")
VERDICTS = ("real", "false_positive", "needs_person")
INPUT_FIELDS = ("claim", "gate", "investigation", "number_check")

# The limits of submit_investigation_report in Lite (InvestigationToolCore: MaxSummaryChars, MaxRootCauseChars,
# MaxEvidenceItems and MaxEvidenceValueChars). Lite refuses a report over a limit and never cuts it, so this step
# never sends a text over one. Lite counts a text in UTF-16 units, so this step does too (utf16_len).
MAX_SUMMARY_CHARS = 4000
MAX_ROOT_CAUSE_CHARS = 8000
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_VALUE_CHARS = 1000
MAX_EVIDENCE_BYTES = 32768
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

# The names of the arguments that the tools of components/investigation-step/tools.json take (the Lite tools of that
# list). A tool call of the agent carries the agent's own text in its input, so only these names, with a value of a
# fixed shape, go into the evidence of a report that carries the agent's text. Nothing of the input goes in a report that
# does not.
ARGUMENT_NAMES = frozenset((
    "server_name", "hours_back", "database_name", "as_of", "limit", "top", "bucket_minutes", "collector_name",
    "wait_type", "tag", "min_dop", "full_text", "full_detail", "full_graph", "parallel_only",
))
MAX_ARGUMENT_UNITS = 128
# A text value of an argument: names, timestamps and wait types, with the backslash of an instance name. No white space.
ARGUMENT_TEXT = re.compile(r"[A-Za-z0-9_.:+\\\-]+")
# A number value of an argument is a whole number of at most this many digits, or a plain decimal (no exponent, which
# Lite's size count would widen to every digit) of at most this many characters.
MAX_ARGUMENT_NUMBER_DIGITS = 15
MAX_ARGUMENT_NUMBER_CHARS = 20
# A fixed text names an integer by its shape when the integer has more digits than this.
MAX_SHOWN_DIGITS = 20

# The tools that take no window: a call of them is for this run when it names the server. Every other tool of the step reads
# a window, so its call is for this run only when it read the window of the finding. This mirrors TOOLS_WITHOUT_WINDOW of
# check_input (engines/morning-check/check_input.py), which leaves every other call out of the data of the number check.
TOOLS_WITHOUT_WINDOW = frozenset(("list_servers", "get_collection_health", "get_object_locking"))
WHOLE_NUMBER = re.compile(r"[0-9]+")
# The shapes of as_of that count, those that check_input reads (mc_common.parse_time with MINUTE_TIME): the extended form with
# a capital T, seconds or none, a fraction, and Z or an offset. A space, a lower-case t or z and the basic form (`20260115T...`,
# which Python 3.11 reads and 3.10 does not) are left out, so the same input counts on every Python of the matrix and is the
# same call that the number check keeps. A time with no zone is refused by parse_time.
AS_OF_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})")
# The hours of the window of a finding: it ends at brief.composed_at and starts this many hours earlier (WINDOW_HOURS of
# components/investigation-request/request.py).
WINDOW_HOURS = 1

GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# Text of the agent goes into a fixed text only in these shapes, and only when it is also the name of a tool in tool_data
# or a key of that tool's answer: a bare tool name, a field name, a number as the number check wrote it. Each is matched
# whole with fullmatch: "$" would let one trailing newline through.
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}")
NUMBER_TOKEN = re.compile(r"[0-9A-Za-z+\-.,:/%]{1,40}")

# No fixed text of this step holds an apostrophe: Lite's maskLiterals masks the text from an apostrophe to the next one,
# or to the end of the text when there is no next one, when a report is read back. One unclosed apostrophe cut the
# closing sentence of a report (#214).
CLOSING = "The summary that the agent wrote is not sent. A person must look at this request."
# The text that replaces a fixed text that would be longer than Lite takes.
SHORT_FIXED_TEXT = "Could not check. The fixed text of this report was too long to send. " + CLOSING
# The sentence for a report that goes out as the fixed text when no rule gave a sentence of its own.
NO_PARTS_TEXT = "The report could not be made from the parts."
GENERIC_PART = "a part the agent named"
GENERIC_TOOL = "a tool the agent named"
GENERIC_FIELD = "a field not in the answer"


class InputProblem(Exception):
    """One value in the input is not valid."""


def shown(value):
    """A short form of an input value for a message."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def utf16_len(text):
    """The length of text in UTF-16 units, which is how Lite counts it. A lone surrogate counts as one unit."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def kind_of(value):
    """What a value is, never the value: the words for the type of a value that the agent gave."""
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "a flag"
    if is_number(value):
        return "a number"
    if isinstance(value, str):
        return "a text"
    if isinstance(value, list):
        return "a list"
    return "an object"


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
        if not isinstance(value, str) or not GUID.fullmatch(value):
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
        and inv.get("tool_data_truncated") is False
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


# The categories of a character that no text of this step may hold, except the line feed, the carriage return and the tab of a
# summary: Cc (an escape, a bell, a null, DEL, a C1 control), Cf (format characters: bidi controls such as U+202E, zero-width
# characters such as U+200B, U+FEFF), Zl and Zp (the line and paragraph separators U+2028 and U+2029). Lite takes the text as
# written, and a reader of the report sees such a character as nothing, or as a changed order of the text around it.
STRAY_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp"))


def is_stray_character(char):
    return unicodedata.category(char) in STRAY_CATEGORIES


def summary_has_stray_control(agent):
    """The summary holds a character of STRAY_CATEGORIES (a control, format, line separator or paragraph separator character)
    other than a line feed, a carriage return or a tab. The summary goes to Lite as written, so such a character would reach
    every reader of the report."""
    return any(is_stray_character(c) and c not in "\n\r\t" for c in agent["summary"])


def write_up_fits(agent):
    """The summary has text, is short enough for Lite, which refuses a long one and never cuts it, and holds no control,
    format, line separator or paragraph separator character but a line break or a tab."""
    return 0 < utf16_len(agent["summary"].strip()) <= MAX_SUMMARY_CHARS and not summary_has_stray_control(agent)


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


def answer_pairs(value):
    """Every key of an object anywhere in value, with the value under it, found without recursion."""
    stack = [value]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            for key, child in value.items():
                yield key, child
                stack.append(child)
        elif isinstance(value, list):
            stack.extend(value)


# The echo rule of the number check, copied here because a component never imports an engine (CONTRIBUTING.md, rule 1). It is the
# same code as _whole_number, NUMBER_WITH_UNIT, _plain_number, _read_number, same_input_value and without_echoed_inputs of
# engines/morning-check/check_input.py. A test of this folder (test_report.py, the parity of the echo rule) runs both on the same
# inputs and fails when they decide differently, so the two cannot drift apart (the same way as REPORT_WORKFLOWS of
# components/workflow-spec/check_workflow.py).
def _whole_number(value):
    """The int that an integer or the text of one stands for, or None. A flag is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


# A number and a unit of letters after it, with no space or one: `37h`, `37 h`, `1.5 hours`. A word after it, a letter
# before it or a second space is not a unit.
NUMBER_WITH_UNIT = re.compile(r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?|[+-]?[0-9]+\.)[ ]?[A-Za-z]+\Z")


def _plain_number(text):
    """The int or the float that the text stands for, or None. Integer text is read as an int, so it stays exact."""
    whole = _whole_number(text)
    if whole is not None:
        return whole
    try:
        return float(text.strip())
    except ValueError:
        return None


def _read_number(value):
    """The number that a value stands for, or None: an int or a float is itself, a flag is none, and a string is the number
    that it reads as, with or without a unit of letters after it."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return None
    plain = _plain_number(value)
    if plain is not None:
        return plain
    unit = NUMBER_WITH_UNIT.match(value.strip())
    if unit is None:
        return None
    return _plain_number(unit.group(1))


def same_input_value(left, right):
    """True when two JSON values are the same value. A flag is not a number here. A number and a string that reads as that
    number are the same value, in either order. Two integers, or integers and the text of integers, are compared as integers,
    so the comparison is exact above 2**53. Any other pair reads text as a float. Two strings that both read as numbers are
    compared as numbers, and a number followed by a unit of letters (`37h`, `37 h`) is the same value as the bare number."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    whole_left, whole_right = _whole_number(left), _whole_number(right)
    if whole_left is not None and whole_right is not None:
        return whole_left == whole_right
    if isinstance(left, str) or isinstance(right, str):
        read_left, read_right = _read_number(left), _read_number(right)
        if read_left is not None and read_right is not None:
            return read_left == read_right
    return left == right


def without_echoed_inputs(result, given):
    """The result of a call without the top-level keys that repeat an input of the call, by name and by value. Lite answers a
    read with the window it was asked for, so a `hours_back` that the agent chose comes back as a number of the answer. Only
    the top level of the result is read, and only a key with the same name and the same value."""
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: v for k, v in result.items() if not (k in given and same_input_value(given[k], v))}


def answer_of(call):
    """The answer of a call without the top-level keys that repeat an input of the call. Lite answers a read with the window
    that it was asked for, so a `hours_back` or `server_name` that the agent chose comes back in the answer: it is the agent's
    own text, not something Lite measured, so a cited value that only an echo holds is not in the answer."""
    return without_echoed_inputs(call.get("result"), call.get("input"))


def field_in_calls(field, calls):
    """The field is a key, at any depth, of the answer of one of the calls."""
    return any(key == field for call in calls for key, _ in answer_pairs(answer_of(call)))


def pair_in_calls(field, value, calls):
    """The cited field is a key in the answer of one of the calls, and the value under that key is, exactly, the cited
    number, text or flag. A value that is under another field does not count. A list held directly under the field counts
    when one of its plain items is that value (`"ids": [4, 7]` holds 7): answer_pairs yields the list as the child of the key,
    and the items of a list under a list are not read (#123, PR 139)."""
    wanted = leaf_key(value)
    if wanted is None:
        return False

    def holds(child):
        if isinstance(child, list):
            return any(leaf_key(item) == wanted for item in child)
        return leaf_key(child) == wanted

    return any(key == field and holds(child) for call in calls for key, child in answer_pairs(answer_of(call)))


def argument_value_ok(value):
    """A value of a tool argument that may be repeated: a flag, a number of a plain shape, or text of a plain shape."""
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return abs(value) < 10 ** MAX_ARGUMENT_NUMBER_DIGITS
    if isinstance(value, float):
        text = repr(value)
        return math.isfinite(value) and "e" not in text and len(text) <= MAX_ARGUMENT_NUMBER_CHARS
    if isinstance(value, str):
        return utf16_len(value) <= MAX_ARGUMENT_UNITS and ARGUMENT_TEXT.fullmatch(value) is not None
    return False


def allowed_arguments(tool_input):
    """The arguments of a call that may be repeated: the names of the tools' arguments, each with a value of a plain
    shape. The input is what the agent sent, so every other name and every other value is dropped."""
    if not isinstance(tool_input, dict):
        return {}
    return {name: value for name, value in tool_input.items() if name in ARGUMENT_NAMES and argument_value_ok(value)}


def tool_arguments(call):
    """The allowed arguments of one call of tool_data."""
    return allowed_arguments(call.get("input", {}))


def has_control_character(value):
    """The text holds a character of STRAY_CATEGORIES (a line feed, an escape, DEL, a C1 control, a bidi or zero-width format
    character, a line or paragraph separator). Such a character goes to Lite as written, and a person reads the evidence as
    plain text."""
    return isinstance(value, str) and any(is_stray_character(c) for c in value)


def pair_text(field, value):
    """field=value, with a text value written as JSON text, quotes and escapes included, so that a name which holds a comma
    and an equals sign reads as one value, never as a further field=value pair. A field that is not shaped as a field name is
    written as JSON text too, so a key such as `a, b=2` is one name and never a further pair."""
    name = field if FIELD_NAME.fullmatch(field) else json.dumps(field, ensure_ascii=False)
    return f"{name}={json.dumps(value, ensure_ascii=False)}"


def key_numbers_text(pairs):
    """field=value pairs, joined with commas, within the limit of one text in the evidence of Lite (counted in UTF-16
    units). A pair that does not fit is counted, never cut."""
    shown_pairs = []
    size = 0
    for index, pair in enumerate(pairs):
        text = pair_text(*pair)
        room = size + utf16_len(text) + (2 if shown_pairs else 0)
        if room > MAX_EVIDENCE_VALUE_CHARS - 40:
            return ", ".join(shown_pairs + [f"... ({len(pairs) - index} more not shown)"])
        shown_pairs.append(text)
        size = room
    return ", ".join(shown_pairs)


def evidence_entry(tool, arguments, key_numbers, basis):
    return {"tool": tool, "arguments": arguments, "key_numbers": key_numbers, "basis": basis}


def known_tools(tool_data):
    """The names of the tools that tool_data holds a call of."""
    return {entry["tool"] for entry in tool_data}


def parse_time(text):
    """A time with a zone as an aware datetime, else None."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    # Lite writes seven fractional digits, and Python 3.10 reads only three or six: the fraction is cut or padded to six, as
    # components/investigation-request/request.py does, so composed_at is read the same on every Python of the matrix.
    text = re.sub(r"\.([0-9]+)", lambda found: "." + found.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def run_of(claim):
    """(server keys, end of the window, hours of the window) of the finding, or None when the claim has no usable server or
    composed_at: then no call counts as data for a cited value. They come from the claim, not from the agent's write-up, which
    is the agent's text. This reads the claim as components/investigation-request/request.py builds the finding from it (not
    imported: components do not import each other): the server is claim.brief.request.server, the display name is
    claim.brief.request.display_name (text, else none), the window ends at claim.brief.composed_at as Lite wrote it, and
    it starts WINDOW_HOURS earlier. The server keys are the server name and the display name, each stripped and case folded
    (Lite takes either in server_name, and list_servers answers with both: #85, engines/morning-check/check_input.py)."""
    brief = claim.get("brief")
    request = brief.get("request") if isinstance(brief, dict) else None
    if not isinstance(request, dict):
        return None
    server = request.get("server")
    end = parse_time(brief.get("composed_at"))
    if not isinstance(server, str) or not server.strip() or end is None:
        return None
    keys = {server.strip().casefold()}
    display_name = request.get("display_name")
    if isinstance(display_name, str) and display_name.strip():
        keys.add(display_name.strip().casefold())
    return (keys, end, WINDOW_HOURS)


def call_is_for_run(call, run):
    """The call named the server of the finding (its server name or its display name) and, unless the tool takes no window,
    read the window of the finding: as_of is its end and hours_back is its hours. A call with no server, or for another
    window, says nothing about it."""
    if run is None:
        return False
    servers, end, hours = run
    given = call.get("input", {})
    if call["tool"] == "list_servers" and not given:
        # The prompt tells the agent to call list_servers with no arguments: it lists every server, so it has no server to name.
        return True
    name = given.get("server_name")
    if not isinstance(name, str) or name.strip().casefold() not in servers:
        return False
    if call["tool"] in TOOLS_WITHOUT_WINDOW:
        return True
    # as_of and hours_back are read as check_input reads them (hours_of and window_mismatch in engines/morning-check/
    # check_input.py), so a call counts here only when the number check keeps it as data too: an integral float (`1.0`) is the
    # hours, and as_of has the shape of AS_OF_SHAPE. A flag is not hours, and text is read as digits (#123, PR 139).
    hours_back = given.get("hours_back")
    whole = hours_back if isinstance(hours_back, int) and not isinstance(hours_back, bool) else None
    if isinstance(hours_back, float) and hours_back.is_integer():
        whole = int(hours_back)
    if isinstance(hours_back, str) and WHOLE_NUMBER.fullmatch(hours_back.strip()):
        try:
            whole = int(hours_back)
        except ValueError:
            # Python refuses to convert a string of more than 4300 digits. That is not the hours of the window, so the call
            # does not count (check_input reads such a string as unreadable in the same way), and the step does not stop.
            whole = None
    as_of = given.get("as_of")
    return isinstance(as_of, str) and AS_OF_SHAPE.fullmatch(as_of.strip()) is not None and parse_time(as_of) == end and whole == hours


def cited_evidence(agent, tool_data, claim):
    """One entry for each call that holds a cited value, in the order first cited, with that call's allowed arguments and
    its field=value pairs, basis verified. A cited value is found in the first call of its tool that gave an answer for the
    server and window of the finding and holds the field with that value. Returns (entries, missing): missing names each
    cited value that no such call holds, and each cited tool that has no such call."""
    known = known_tools(tool_data)
    run = run_of(claim)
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
        calls = [call for call in worked_calls(tool_data, tool) if call_is_for_run(call, run)]
        if not calls:
            missing.append(f"{tool_label(tool, known)} was cited and has no call that gave an answer for this server and window")
            continue
        held = {}
        for field, value in pairs[tool]:
            if has_control_character(value):
                missing.append(f"a value of {field_label(field, calls)} from {tool_label(tool, known)} has a control or format character, "
                               "so it is not cited")
                continue
            index = next((i for i, call in enumerate(calls) if pair_in_calls(field, value, [call])), None)
            if index is None:
                missing.append(f"a value of {field_label(field, calls)} from {tool_label(tool, known)} is not in its answers: {value_label(value)}")
            elif has_control_character(field):
                # The key is in the answer, so it would be written as a name in the evidence that goes to Lite.
                missing.append(f"a value of {field_label(field, calls)} from {tool_label(tool, known)} has a control or format character, "
                               "so it is not cited")
            else:
                held.setdefault(index, []).append((field, value))
        for index, chosen in held.items():
            entries.append(evidence_entry(tool_label(tool, known), tool_arguments(calls[index]), key_numbers_text(chosen), "verified"))
    return entries, missing


def called_evidence(tool_data):
    """One entry for each tool that was called, from tool_data alone, with no arguments: the input of a call is what the
    agent sent. Used when the write-up was not checked, so nothing of the agent is in it."""
    known = known_tools(tool_data)
    order = []
    for entry in tool_data:
        if entry["tool"] not in order:
            order.append(entry["tool"])
    return [
        evidence_entry(
            tool_label(tool, known), {},
            "not checked" if worked_calls(tool_data, tool) else "status=error", "inferred",
        )
        for tool in order
    ]


def unread_evidence(unread, tool_data):
    """One entry for each part that was not read, with its status word. The name of a part is the agent's text, so it
    goes in only when it is the name of a tool in tool_data."""
    known = known_tools(tool_data)
    return [
        evidence_entry(part_label(part, known), {}, f"status={word}", "inferred")
        for part, word in unread[:MAX_UNREAD_ENTRIES]
    ]


def tool_label(tool, known):
    """The tool by name when it is a tool in tool_data and a bare tool name, else a generic label."""
    return tool if tool in known and TOOL_NAME.fullmatch(tool) else GENERIC_TOOL


def field_label(field, calls):
    """The field by name when it is a key of the answer of one of the calls and a field name, else a generic label."""
    return field if FIELD_NAME.fullmatch(field) and field_in_calls(field, calls) else GENERIC_FIELD


def value_label(value):
    """A cited number as a number, short; a whole number of many digits by its shape; any other value as a kind."""
    if isinstance(value, int) and not isinstance(value, bool):
        digits = len(str(abs(value)))
        return json.dumps(value) if digits <= MAX_SHOWN_DIGITS else f"a number of {digits} digits"
    return json.dumps(value) if is_number(value) else "a text or flag value"


def part_label(part, known):
    """The part by name when it is a tool in tool_data and a bare tool name, else a generic label."""
    return part if part in known and TOOL_NAME.fullmatch(part) else GENERIC_PART


def number_label(number):
    return number if NUMBER_TOKEN.fullmatch(number) else "a number in a form that cannot be shown"


def named(items, label):
    """The first MAX_NAMED items, comma separated, and a count of the rest."""
    text = ", ".join(label(item) for item in items[:MAX_NAMED])
    if len(items) > MAX_NAMED:
        text += f" and {len(items) - MAX_NAMED} more"
    return text


def evidence_ok(agent, missing, evidence_fit=True):
    """The write-up cites evidence, every cited value is in the data of its tool (missing is empty), the text fits Lite
    and so does the evidence of the report (evidence_fit). A cited value that is not in the data is a number that the
    number check did not look at and could not vouch for."""
    return (agent is not None and agent["readable"] and not missing and bool(agent["evidence"]) and write_up_fits(agent)
            and evidence_fit)


def longest_string_units(value):
    """The longest text anywhere in value, in UTF-16 units. Object keys are not counted: Lite does not count them."""
    longest = 0
    stack = [value]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str):
            longest = max(longest, utf16_len(value))
    return longest


def evidence_fits(entries):
    """The evidence is within Lite's limits: at most 50 items, no text over 1,000 UTF-16 units, and at most 32,768 bytes
    as PostgreSQL prints it. Lite refuses a report over a limit, so the report is not sent with the agent's text then. The
    size is the length of the JSON with ', ' and ': ' between members and every non-ASCII character escaped, which is
    never fewer bytes than Lite counts, plus the 5 bytes by which Lite widens U+007F. A bare NaN or Infinity is not JSON,
    and Lite refuses it, so it does not fit."""
    try:
        text = json.dumps(entries, allow_nan=False)
    except ValueError:
        return False
    return (
        len(entries) <= MAX_EVIDENCE_ITEMS
        and longest_string_units(entries) <= MAX_EVIDENCE_VALUE_CHARS
        and len(text) + 5 * text.count("\x7f") <= MAX_EVIDENCE_BYTES
    )


def write_up_agrees(inv, agent):
    """The write-up does not say ok while the step says another word. The runner turns the step status to that word when the
    write-up hides a failed read, so an ok write-up beside it is a write-up that the runner overruled."""
    return inv is None or agent is None or not agent["readable"] or not (agent["status"] == "ok" and inv["status"] != "ok")


def agent_text_allowed(gate_ok, check_ok, data_whole, cited_ok, agrees=True):
    """The agent's text goes out only when the number check passed against the whole data, the gate passed, the
    evidence it cites is in that data, and the write-up agrees with the step on what was read."""
    return gate_ok and check_ok and data_whole and cited_ok and agrees


def choose_verdict(gate_ok, read, unread, check_ok, cited_ok, agent_word):
    """needs_person unless every part was read and checked and a verdict came back, then the agent's verdict."""
    if gate_ok and read and not unread and check_ok and cited_ok and agent_word is not None:
        return agent_word
    return "needs_person"


def fixed_text(problems):
    """The text that replaces the agent's: what was wrong, and the numbers that were not found. Each sentence is made by
    this step from words that it holds, from status words and from shapes it checked."""
    return " ".join(["Could not check."] + problems + [CLOSING])


def fit_fixed_text(text):
    """The fixed text, or a shorter fixed text when it is over the limit of the summary or the root cause in Lite."""
    units = utf16_len(text.strip())
    return text if 0 < units <= min(MAX_SUMMARY_CHARS, MAX_ROOT_CAUSE_CHARS) else SHORT_FIXED_TEXT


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
        "evidence": json.dumps(evidence, separators=(",", ":"), allow_nan=False),
        "summary": summary,
    }


def status_kind(value):
    """A status word of the agent as one of the six words, else what the value is: never the agent's text."""
    return value if isinstance(value, str) and value in STATUS_WORDS else kind_of(value) + " that is not a status word"


def assemble_evidence(entries, gate, gate_ok, agent, inv, tool_data):
    """The evidence list of the report: the entries of the tools, the gate first when it did not pass, the parts that were
    not read last, at most 50 (the rest are cut), and never empty."""
    if not gate_ok:
        entries = [evidence_entry("collection-health-gate", {}, f"status={gate['status']}", "verified")] + entries
    entries = entries + (unread_evidence(agent["unread"], tool_data) if agent is not None and agent["readable"] else [])
    if not entries:
        entries = [evidence_entry("investigation-step", {}, "status=" + (inv["status"] if inv is not None else "not_run"), "inferred")]
    return entries[:MAX_EVIDENCE_ITEMS]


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
            if not write_up_agrees(inv, agent):
                reasons.append("the write-up says every part was read, and the step says it was not")
                texts.append("The write-up says every part was read, but the investigation step says it was not.")
        elif agent is not None and not agent["readable"]:
            reasons.append(f"the investigation answer is not readable: {agent['why']}")
            texts.append("The answer of the investigation could not be read.")
        elif agent is not None and agent["status"] != "ok":
            reasons.append(f"the write-up status is {status_kind(agent['status'])}, not ok")
            texts.append("The write-up of the investigation did not say that every part was read.")
        if inv.get("tool_data_truncated") is not False:
            reasons.append("the data of the calls was cut, so the write-up cannot be checked against it")
            texts.append("The data of the calls was cut, so the write-up could not be checked against it.")
        if has_unread_parts(agent):
            names = named(agent["unread"], lambda item: f"{part_label(item[0], known_tools(tool_data))} ({item[1]})")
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
    evidence_fit = True
    if agent is not None and agent["readable"] and check_ok and gate_ok:
        entries, missing = cited_evidence(agent, tool_data, claim)
        if missing:
            reasons.append(f"{len(missing)} cited value(s) or tool(s) not in the data of the calls")
            texts.append("Evidence the agent cited could not be found in the answers of the calls: "
                         + "; ".join(missing[:MAX_NAMED]) + (f"; and {len(missing) - MAX_NAMED} more" if len(missing) > MAX_NAMED else "") + ".")
        elif not agent["evidence"]:
            reasons.append("the write-up cites no evidence")
            texts.append("The write-up cites no evidence.")
        elif summary_has_stray_control(agent):
            reasons.append("the summary holds a control, format or separator character")
            texts.append("The write-up holds a control, format or separator character.")
        elif not write_up_fits(agent):
            reasons.append(f"the summary is empty or longer than the {MAX_SUMMARY_CHARS} characters that Lite accepts")
            texts.append(f"The write-up is empty or longer than the {MAX_SUMMARY_CHARS} characters that Lite accepts.")
        elif not evidence_fits(assemble_evidence(entries, gate, gate_ok, agent, inv, tool_data)):
            # Lite refuses evidence over its limits, and a report that is refused is lost: send the fixed text instead.
            evidence_fit = False
            reasons.append("the evidence with the cited values is over the limits of Lite")
            texts.append("The evidence with the cited values is over the limits that Lite accepts.")
    data_whole = inv is not None and inv.get("tool_data_truncated") is False
    cited_ok = evidence_ok(agent, missing, evidence_fit)
    text_ok = agent_text_allowed(gate_ok, check_ok, data_whole, cited_ok, write_up_agrees(inv, agent))
    if not text_ok:
        entries = called_evidence(tool_data)

    verdict_word = agent_verdict(agent)
    if agent is not None and agent["readable"] and verdict_word is None:
        reasons.append("no verdict came back" if agent["verdict"] is None else f"the verdict is {kind_of(agent['verdict'])}, not real, false_positive or needs_person")
        texts.append("The agent gave no verdict.")

    verdict = choose_verdict(gate_ok, investigation_read(inv, agent), has_unread_parts(agent), check_ok, cited_ok, verdict_word)
    if not reasons:  # no rule above fired, so the agent's verdict is the one that goes out
        reasons.append(f"every part was read and checked: the verdict of the agent, {verdict}, is kept")

    entries = assemble_evidence(entries, gate, gate_ok, agent, inv, tool_data)

    if text_ok:
        summary = agent["summary"].strip()
        root_cause = summary
    else:
        summary = root_cause = fit_fixed_text(fixed_text(texts or [NO_PARTS_TEXT]))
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
