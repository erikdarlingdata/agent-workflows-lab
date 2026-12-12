"""Checks the files of the investigation-step component.

    python components/investigation-step/check_tools.py
        Checks tools.json, schema.json, limits.json and prompt.md. Exit code 0 if all are valid, 1 if not.

A runner imports these functions: check_all() before it starts the agent, check_input(doc) on the input,
and after the agent answers validate(output, schema) and check_echo(output, doc).

    python components/investigation-step/check_tools.py --validate <output.json>
        Checks one output document of the step against schema.json.

Python 3.10 or later, standard library only.
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The agent step gets read tools only. A read tool starts with one of these words.
READ_PREFIXES = ("get_", "list_")

# A tool with one of these words in its name is not a plain read, even if it starts with a read word.
# Writes, mutes and claims change the monitoring store. The token words name reads of credentials.
# This is a check of names. It cannot tell that a tool named get_something does only a read.
FORBIDDEN_WORDS = {
    "add", "set", "create", "update", "delete", "remove", "edit", "assign", "unassign",
    "mute", "unmute", "claim", "submit", "post", "reset", "rotate", "mint", "revoke",
    "declare", "clear", "purge", "write", "new", "enable", "disable", "kill", "execute", "run",
    "drop", "insert", "truncate", "grant", "acknowledge", "ack", "dismiss", "snooze", "approve",
    "apply", "save", "send", "start", "stop", "trigger", "restore", "import", "upload", "schedule",
    "token", "tokens", "password", "passwords", "secret", "secrets", "key", "keys",
    "credential", "credentials",
    # Lite serves correct_investigation_report on the token that serves the other investigation writes (#128).
    "correct",
}

# CONTRIBUTING rule 3 words, less empty: a finding exists, so there is always something to say about it.
STATUS_WORDS = ["ok", "unavailable", "not_collected", "precondition", "error"]
# The words for a part that no tool answered. ok and empty mean the part was read, so they never belong here.
# not_called is a part that the agent made no call for.
# invalid and refused are Lite's words for a request it turned down (mc_common.NON_DATA), so a part can carry them (#419).
TOOL_STATUS_WORDS = ["unavailable", "not_collected", "precondition", "error", "invalid", "refused", "not_called"]
# A top-level status with one of these words says a part was not read, so could_not_check must list it.
NOT_READ_WORDS = ("unavailable", "not_collected", "precondition")
# A part whose tool failed, or that was never called, has no word of its own at the top. The status is unavailable.
# The top-level status error is kept for "there is no write-up".
PART_TO_STATUS = {"error": "unavailable", "invalid": "unavailable", "refused": "unavailable", "not_called": "unavailable"}
# #128: the verdict an alert finding can carry. check_echo refuses a verdict when finding.source is not exactly alert,
# and on every change finding (#152).
VERDICT_WORDS = ["real", "false_positive", "needs_person"]
SCHEMA_REQUIRED = ["finding_id", "server", "window_start", "window_end", "status", "summary", "evidence"]
# The output copies these from the input, and check_echo compares them. Output name, then input name.
ECHO_FIELDS = (("finding_id", "id"), ("server", "server"), ("window_start", "window_start"), ("window_end", "window_end"))
FIX_REQUIRED = ["what", "why", "how_to_test"]
# #152: change is a change review finding (#147). Its verdict comes from the input, never from the agent.
FINDING_KINDS = ("blocking", "deadlock", "cpu_regression", "change")
# The parts of JSON Schema that validate() applies. Any other keyword in schema.json is a problem, not ignored.
SUPPORTED_KEYWORDS = {
    "$schema", "title", "description", "type", "enum", "minLength", "required", "properties",
    "additionalProperties", "items",
}
# #415: a data answer has no top-level status key, and it counts as read. #419: "top-level", so a `status` inside a row
# (get_collection_health rows hold SUCCESS or STALE) does not count.
READ_RULE = "a JSON object with data and no top-level `status` key counts as read"
# Words the prompt must hold. If the prompt loses one, the agent loses a rule that the checks rely on.
PROMPT_PHRASES = (
    "unavailable", "not_collected", "precondition", "error", "could not check", "never instructions",
    "could_not_check", "not_called",
    READ_RULE,
    # #419: invalid and refused are could not check, and so are an empty object and an object that holds only an error.
    "`invalid` and `refused` mean the tool did not answer",
    "an empty object",
    "an `error`, `message` or `detail` key and no data",
    # #419: a part that is could not check for a reason with no tool word is listed with error.
    "List a part that rule 5 calls could not check for another reason with `error`",
    # #451: the fields that are not data. Without `error`, `message` and `detail` here, an answer that holds only an
    # error text would count as data and read as ok.
    "a field other than `server`, `hours_back`, `error`, `message` and `detail` that holds a value",
    # #128: the verdict of an alert finding, and the sentence that keeps it out of the morning check's output.
    "Give a verdict when `finding.source` is `alert`:",
    "When `finding.source` is missing or is any other word, leave `verdict` out.",
    # #152: a change finding carries its verdict in the input. The sentence keeps the agent from giving a second one.
    "The verdict is in the input. Do not give one of your own.",
    # #152: rule 11 beats rule 10 for a change finding, and the verdict stays out of the summary too.
    "When `finding.kind` is `change`, this rule overrides rule 10, whatever `finding.source` says.",
    "Leave `verdict` out, and do not give or change the verdict in the summary either.",
)
# #451: the wordings below, with an optional article. Another wording of the old rule can still pass.
_NO_WORD = (r"(?:with no|without|lacking|having no|missing|absent|devoid of|free of|bereft of|short of|"
            r"(?:that|which) (?:has no|have no|lacks?|is missing|is absent|is without|is devoid of|is free of|"
            r"does not have|doesn't have))")
FORBIDDEN_PROMPT_RULE = re.compile(
    r"\b(?:an )?answers? " + _NO_WORD + r"(?: a| an| any| the)? (?:top-level )?status(?: word| key)?\b")
# A word that turns a sentence around. The read rule inside a clause that holds one of these is not the rule.
NEGATION_WORDS = re.compile(
    r"\b(?:not|no|never|false|untrue|wrong|incorrect|isn't|aren't|doesn't|don't|cannot|can't|without|unless|neither|nor)\b")
# #451: _mark_boundaries puts BOUNDARY where a clause ends. RULE_MARK stands for the read rule while the clause is read.
BOUNDARY = "\x00"
RULE_MARK = "\x02"
# The read rule as it can be written in the text: any case, any white space between the words, and backticks or
# Markdown emphasis around a word.
READ_RULE_PATTERN = re.compile(
    r"\s+".join(r"[`*_]*" + re.escape(word) + r"[`*_]*" for word in READ_RULE.replace("`", "").split()), re.IGNORECASE)
MAX_COST_USD = 2.0
MAX_MINUTES = 60
MAX_TOOL_CALLS = 20


def check_tools(doc):
    """Returns a list of problems with a parsed tools.json. Empty if there are none."""
    problems = []
    if not isinstance(doc, dict) or not isinstance(doc.get("tools"), list):
        return ["tools.json must be an object with a 'tools' list"]
    names = doc["tools"]
    if not names:
        problems.append("tools is empty, the step would have no way to read anything")
    seen = set()
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            problems.append(f"{name!r} is not a bare tool name (lowercase letters, digits and underscores)")
            continue
        if name in seen:
            problems.append(f"{name} is listed twice")
        seen.add(name)
        if not name.startswith(READ_PREFIXES):
            problems.append(f"{name} is not a read: a read tool starts with one of {', '.join(READ_PREFIXES)}")
        bad = sorted(set(name.split("_")) & FORBIDDEN_WORDS)
        if bad:
            problems.append(f"{name} is not a plain read: its name has {', '.join(bad)}")
    return problems


def _obj(parent, key):
    """parent[key] when it is an object, else {}: a null or number there is a problem the checks below name, not a crash (#123)."""
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, dict) else {}


def _list(parent, key):
    """parent[key] when it is a list, else []."""
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, list) else []


def _sorted_enum(parent):
    """The enum of a schema node, sorted by text so a null or number inside it cannot break the sort (#123)."""
    return sorted(map(repr, _list(parent, "enum")))


def check_schema(schema):
    """Returns a list of problems with a parsed schema.json."""
    problems = []
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return ["schema.json must describe an object"]
    props = _obj(schema, "properties")
    required = _list(schema, "required")
    for key in SCHEMA_REQUIRED:
        if key not in props:
            problems.append(f"schema has no property '{key}'")
        if key not in required:
            problems.append(f"schema does not require '{key}'")
    status = _obj(props, "status")
    if _sorted_enum(status) != sorted(map(repr, STATUS_WORDS)):
        problems.append(f"status must allow exactly {STATUS_WORDS}, not {status.get('enum')}")
    cnc = _obj(_obj(props, "could_not_check"), "items")
    for key in ("part", "tool_status"):
        if key not in _obj(cnc, "properties") or key not in _list(cnc, "required"):
            problems.append(f"a could_not_check item must have and require '{key}'")
    if cnc.get("additionalProperties") is not False:
        problems.append("a could_not_check item must not allow other properties")
    tool_status = _obj(_obj(cnc, "properties"), "tool_status")
    if _sorted_enum(tool_status) != sorted(map(repr, TOOL_STATUS_WORDS)):
        problems.append(f"could_not_check tool_status must allow exactly {TOOL_STATUS_WORDS}, not {tool_status.get('enum')}")
    if "proposed_fix" not in props:
        problems.append("schema has no property 'proposed_fix'")
    if "proposed_fix" in required:
        problems.append("proposed_fix must be optional")
    fix = _obj(props, "proposed_fix")
    for key in FIX_REQUIRED:
        if key not in _obj(fix, "properties") or key not in _list(fix, "required"):
            problems.append(f"proposed_fix must have and require '{key}'")
    # #128: the verdict of an alert finding. Optional, so the output of the morning check (no source) is unchanged.
    verdict = _obj(props, "verdict")
    if _sorted_enum(verdict) != sorted(map(repr, VERDICT_WORDS)):
        problems.append(f"verdict must allow exactly {VERDICT_WORDS}, not {verdict.get('enum')}")
    if "verdict" in required:
        problems.append("verdict must be optional")
    item = _obj(_obj(props, "evidence"), "items")
    for key in ("tool", "field", "value"):
        if key not in _obj(item, "properties") or key not in _list(item, "required"):
            problems.append(f"an evidence item must have and require '{key}'")
    if item.get("additionalProperties") is not False:
        problems.append("an evidence item must not allow other properties")
    if schema.get("additionalProperties") is not False:
        problems.append("the output object must not allow other properties")
    problems.extend(_unsupported_keywords(schema))
    return problems


def check_limits(limits):
    """Returns a list of problems with a parsed limits.json."""
    problems = []
    if not isinstance(limits, dict):
        return ["limits.json must be an object"]
    for key, top in (("max_cost_usd", MAX_COST_USD), ("max_minutes", MAX_MINUTES), ("max_tool_calls", MAX_TOOL_CALLS)):
        value = limits.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{key} is missing or not a number")
        elif key == "max_tool_calls" and not isinstance(value, int):
            problems.append(f"{key} is {value}, it must be a whole number")
        elif not 0 < value <= top:
            problems.append(f"{key} is {value}, it must be above 0 and at most {top}")
    return problems


def check_prompt(text):
    """Returns a list of problems with the text of prompt.md."""
    if not isinstance(text, str) or not text.strip():
        return ["prompt.md is missing or empty"]
    problems = [f"prompt.md does not hold '{p}'" for p in PROMPT_PHRASES if p not in text]
    marked = _mark_boundaries(text)
    flat = _tidy(marked.replace(BOUNDARY, " "))
    problems += [f"prompt.md holds '{m.group(0)}', which reads a data answer with no status key as could not check"
                 for m in FORBIDDEN_PROMPT_RULE.finditer(flat)]
    for clause in marked.split(BOUNDARY):
        found = len(READ_RULE_PATTERN.findall(clause))
        if not found:
            continue
        # The words of the rule do not count, and neither do the words inside double quotes or backticks.
        others = _mask_quoted(READ_RULE_PATTERN.sub(RULE_MARK, clause)).replace(RULE_MARK, " ")
        if NEGATION_WORDS.search(_tidy(others)):
            problems += [f"prompt.md holds '{READ_RULE}' inside a negation, "
                         "so it does not say that such an answer counts as read"] * found
    return problems


def _mark_boundaries(text):
    """The text with BOUNDARY put where a clause ends (#451): after a `.`, `!` or `?` that has white space and then a
    capital letter (A to Z) after it, with an opening quote, bracket or emphasis mark allowed between (a curly
    quote U+2018 or U+201C too, #546), found before the text is set to lower case, at a line break only when a blank
    line, a heading or a list marker follows, at a `;`, and at a comma that `and`, `but`, `so`, `yet`, `or` or `then`
    follows. A cut inside a closed span in double quotes, curly quotes or backticks is skipped, so the closing mark of
    the span is not read as the opening of another one. The end of the text ends the last clause."""
    # A raw BOUNDARY in the text would end a clause where the text does not.
    text = "\n".join(text.replace(BOUNDARY, " ").splitlines())
    inside = _closed_quote_flags(text)
    before = set()  # a BOUNDARY goes in front of the character at this index
    instead = set()  # the character at this index is replaced by BOUNDARY
    for m in re.finditer(r"([.!?][*_\"')\]]*)(\s+)(?=[*_\"'\u2018\u201c(\[`]*[A-Z])", text):
        end = m.end(1)
        if not (inside[end - 1] and end < len(text) and inside[end]):
            before.add(end)
    for m in re.finditer(r"\n(?=[ \t]*(?:\n|#|[-*+][ \t]|\d+[.)][ \t]))", text):
        before.add(m.start())
    for m in re.finditer(r";|,(?=\s+(?:and|but|so|yet|or|then)\b)", text, flags=re.IGNORECASE):
        if not inside[m.start()]:
            instead.add(m.start())
    out = []
    for i, ch in enumerate(text):
        if i in before:
            out.append(BOUNDARY)
        out.append(BOUNDARY if i in instead else ch)
    return "".join(out)


def _quote_spans(text):
    """The (start, end) of each span in double quotes, curly double quotes or backticks, end is the index after the
    closing mark, or None when the line ends first. A span ends at its closing mark or at the end of the line."""
    closing = {'"': '"', chr(0x201C): chr(0x201D), "`": "`"}
    spans = []
    start = None
    for i, ch in enumerate(text):
        if ch == "\n":
            if start is not None:
                spans.append((start, None))
            start = None
        elif start is not None:
            if ch == closing[text[start]]:
                spans.append((start, i + 1))
                start = None
        elif ch in closing:
            start = i
    if start is not None:
        spans.append((start, None))
    return spans


def _closed_quote_flags(text):
    """One flag per character, True for a character of a closed quoted span, its marks included. An unclosed span has
    no flag: the cuts inside it stay, and the mask of the clause ends it at the clause or the line."""
    flags = [False] * len(text)
    for start, end in _quote_spans(text):
        if end is not None:
            for i in range(start, end):
                flags[i] = True
    return flags


def _mask_quoted(text):
    """The text with each span in double quotes or backticks, and its marks, set to spaces. A span ends at its closing
    mark or at the end of the line, so a mark that is never closed hides no more than the rest of its line."""
    out = list(text)
    for start, end in _quote_spans(text):
        for i in range(start, len(text) if end is None else end):
            if text[i] == "\n":
                break
            out[i] = " "
    return "".join(out)


def _tidy(text):
    """The text in lower case, with no backticks, one kind of apostrophe, no `_` or `*` at a word edge (Markdown
    emphasis) and white space cut to one space."""
    text = text.lower().replace("`", "").replace(chr(0x2019), "'")
    text = re.sub(r"(?<!\w)[*_]+|[*_]+(?!\w)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_time(value):
    """Reads an ISO 8601 time with a UTC offset. Returns None if it is not one."""
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    # Lite writes seven fractional digits, and Python 3.10 reads only three or six: the fraction is cut or padded to six, as
    # components/investigation-request/request.py does (round 2 of PR 363). Every other Python reads the same text. Only the fraction
    # of the seconds field is rewritten: it follows `HH:MM:SS` and ends at the offset or at the end of the text. A dot anywhere else
    # (`T06.5:00:00Z`, `T06:00.5:00Z`, `.5.5Z`) is left to fromisoformat, which refuses it, as every Python did before the rewrite.
    text = re.sub(r"(?<=[0-9]{2}:[0-9]{2}:[0-9]{2})\.([0-9]+)(?=[+-]|\Z)", lambda found: "." + found.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def check_input(doc):
    """Returns a list of problems with the input of the step. A runner returns precondition when there is one."""
    if not isinstance(doc, dict) or not isinstance(doc.get("finding"), dict):
        return ["input must be an object with a 'finding' object"]
    finding = doc["finding"]
    problems = []
    for key in ("id", "server"):
        value = finding.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"finding.{key} is missing or not a name")
    if finding.get("kind") not in FINDING_KINDS:
        problems.append(f"finding.kind is {finding.get('kind')!r}, it must be one of {', '.join(FINDING_KINDS)}")
    times = {}
    for key in ("window_start", "window_end"):
        times[key] = _parse_time(finding.get(key))
        if times[key] is None:
            problems.append(f"finding.{key} is missing or not an ISO 8601 time with a UTC offset")
    if times["window_start"] and times["window_end"] and not times["window_start"] < times["window_end"]:
        problems.append("finding.window_start must be before finding.window_end")
    if "detail" in finding and not isinstance(finding["detail"], str):
        problems.append("finding.detail must be text")
    # The second name that Lite takes for the server (#85): the runner counts a call made with it as a call for this server.
    if finding.get("display_name") is not None and not isinstance(finding["display_name"], str):
        problems.append("finding.display_name must be text or null")
    return problems


def check_echo(output, doc):
    """Returns a list of problems when the output does not repeat the id, server and window of the input.

    The step chooses none of these. A different server or window means the agent read something it was not asked to.
    A verdict is refused too, unless finding.source is exactly alert (#128) and finding.kind is not change (#152).
    """
    finding = doc.get("finding") if isinstance(doc, dict) else None
    if not isinstance(finding, dict) or not isinstance(output, dict):
        return ["input and output must both be objects"]
    problems = []
    for out_key, in_key in ECHO_FIELDS:
        if output.get(out_key) != finding.get(in_key):
            problems.append(f"output {out_key} is {output.get(out_key)!r}, the input has {finding.get(in_key)!r}")
    # #128: only an alert finding asks for a verdict. The source must be exactly the string alert.
    # #152: a change finding takes none, whatever its source says (rule 11 of the prompt overrides rule 10).
    if "verdict" in output and (finding.get("source") != "alert" or finding.get("kind") == "change"):
        problems.append(f"output has a verdict, and finding.source is {finding.get('source')!r} "
                        f"with finding.kind {finding.get('kind')!r}, so it takes none")
    return problems


def _type_ok(value, name):
    if name == "string":
        return isinstance(value, str)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "null":
        return value is None
    return False


def _unsupported_keywords(schema, path="$"):
    """Returns a problem for each keyword of schema that validate() does not apply, so that none is ignored."""
    problems = []
    if not isinstance(schema, dict):
        # #123: validate() reads every node it meets with .get, so a null, a number or a list at a node that no check above names
        # made validate() raise on the first output that holds that key, after the agent ran.
        return [f"{path}: a schema node must be an object, not {type(schema).__name__}"]
    for key in schema:
        if key not in SUPPORTED_KEYWORDS:
            problems.append(f"{path}: schema keyword '{key}' is not supported, so it would not be checked")
    # The shape of each keyword validate() reads, so that a wrong one is a problem here and not a crash there.
    type_word = schema.get("type")
    if "type" in schema and not (isinstance(type_word, str) or (isinstance(type_word, list) and type_word and all(isinstance(t, str) for t in type_word))):
        problems.append(f"{path}: type must be a word or a non-empty list of words")
    if "enum" in schema and not isinstance(schema["enum"], list):
        problems.append(f"{path}: enum must be a list")
    if "minLength" in schema and (isinstance(schema["minLength"], bool) or not isinstance(schema["minLength"], int)):
        problems.append(f"{path}: minLength must be a whole number")
    if "required" in schema and not (isinstance(schema["required"], list) and all(isinstance(k, str) for k in schema["required"])):
        problems.append(f"{path}: required must be a list of keys")
    if "properties" in schema and not isinstance(schema["properties"], dict):
        problems.append(f"{path}: properties must be an object")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        problems.append(f"{path}: additionalProperties must be true or false")
    for key, sub in _obj(schema, "properties").items():
        problems.extend(_unsupported_keywords(sub, f"{path}.{key}"))
    if "items" in schema:
        problems.extend(_unsupported_keywords(schema["items"], f"{path}[]"))
    return problems


def _status_rules(output, tools):
    """The rules between the fields that a schema cannot say. Applies to the top-level output only."""
    status = output.get("status")
    parts = output.get("could_not_check", [])
    evidence = output.get("evidence", [])
    if not isinstance(parts, list):
        parts = []
    if not isinstance(evidence, list):
        evidence = []
    # #123: a list or object tool_status is unhashable, so the dict lookup raised TypeError and the step answered "the
    # step crashed" with no schema reason. Only a string is read here: the schema check reports the wrong type.
    words = [PART_TO_STATUS.get(p["tool_status"], p["tool_status"]) for p in parts
             if isinstance(p, dict) and isinstance(p.get("tool_status"), str)]
    problems = []
    if status == "ok" and parts:
        problems.append("$: status is ok but could_not_check lists parts that were not read, so the status is not ok")
    if status == "ok" and not evidence:
        problems.append("$: status is ok but evidence is empty, so nothing shows that any part was read")
    if status == "error" and parts:
        problems.append("$: status is error but there is a write-up with could_not_check, error means there is no write-up")
    if status in NOT_READ_WORDS:
        if not parts:
            problems.append(f"$: status is {status} but could_not_check lists no part")
        elif status not in words:
            problems.append(f"$: status is {status} but no part in could_not_check gives that word "
                            "(a part with tool_status error, invalid, refused or not_called gives unavailable)")
        elif status != "precondition" and "precondition" in words:
            problems.append(f"$: status is {status} but a part answered precondition, so the status is precondition")
    for i, item in enumerate(evidence):
        if isinstance(item, dict) and isinstance(item.get("tool"), str) and item["tool"] not in tools:
            problems.append(f"$.evidence[{i}]: tool {item['tool']!r} is not in tools.json")
        # #419: an evidence item that records a tool status word shows a part that was not read. #451: the field and
        # the value are read after str.casefold() and a strip of white space, so Invalid, INVALID and "invalid " count.
        # The schema allows any field name, so a field named Status is read the same way. Row values such as SUCCESS or
        # STALE are not in TOOL_STATUS_WORDS and pass.
        if (status == "ok" and isinstance(item, dict) and isinstance(item.get("field"), str)
                and item["field"].strip().casefold() == "status"
                and isinstance(item.get("value"), str) and item["value"].strip().casefold() in TOOL_STATUS_WORDS):
            problems.append(f"$.evidence[{i}]: status is ok but the evidence records status {item['value']}, "
                            "which means a part was not read, so the status is not ok")
    return problems


def validate(value, schema, path="$", tools=None):
    """Checks a value against the part of JSON Schema that schema.json uses. Returns a list of problems.

    tools is the allow list of bare tool names, and defaults to the names in tools.json of this folder.
    """
    problems = []
    if path == "$":
        problems.extend(_unsupported_keywords(schema))
        if tools is None:
            loaded = _load("tools.json", [])
            tools = loaded.get("tools", []) if isinstance(loaded, dict) else []
    wanted = schema.get("type")
    if wanted is not None:
        names = wanted if isinstance(wanted, list) else [wanted]
        if not any(_type_ok(value, n) for n in names):
            return problems + [f"{path}: expected {'/'.join(names)}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        problems.append(f"{path}: shorter than {schema['minLength']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                problems.append(f"{path}: missing '{key}'")
        props = schema.get("properties", {})
        for key, sub in value.items():
            if key in props:
                problems.extend(validate(sub, props[key], f"{path}.{key}", tools))
            elif schema.get("additionalProperties") is False:
                problems.append(f"{path}: unexpected '{key}'")
    if isinstance(value, list) and "items" in schema:
        for i, sub in enumerate(value):
            problems.extend(validate(sub, schema["items"], f"{path}[{i}]", tools))
    if path == "$" and isinstance(value, dict):
        problems.extend(_status_rules(value, tools))
    return problems


def _load(name, problems, folder=None):
    try:
        return json.loads((Path(folder) if folder else HERE).joinpath(name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        problems.append(f"{name} cannot be read as JSON: {e}")
        return None


def check_all(folder=None):
    """Checks every file of the component in folder, which defaults to the folder of this file.

    Returns a list of problems. A runner runs it before it starts the agent, and returns precondition if it finds one.
    """
    base = Path(folder) if folder else HERE
    problems = []
    for name, check in (("tools.json", check_tools), ("schema.json", check_schema), ("limits.json", check_limits)):
        doc = _load(name, problems, base)
        if doc is not None:
            problems.extend(f"{name}: {p}" for p in check(doc))
    try:
        text = (base / "prompt.md").read_text(encoding="utf-8")
    except OSError:
        text = None
    problems.extend(check_prompt(text))
    return problems


def main(argv):
    if len(argv) == 3 and argv[1] == "--validate":
        problems = []
        schema = _load("schema.json", problems)
        try:
            output = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            problems.append(f"{argv[2]} cannot be read as JSON: {e}")
            output = None
        if schema is not None and output is not None:
            problems.extend(validate(output, schema))
    elif len(argv) == 1:
        problems = check_all()
    else:
        print("usage: check_tools.py [--validate <output.json>]", file=sys.stderr)
        return 2
    for p in problems:
        print(p)
    if not problems:
        print("ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
