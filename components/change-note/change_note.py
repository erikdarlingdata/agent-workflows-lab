"""change-note: write the note of one change, with the verdict of change-verdict at the top and nothing of its own.

usage: python change_note.py [input.json]

Reads one JSON object from the named file, or from standard input: the output of change-verdict, the change set, the
two gates, and the outputs of investigation-step and number-check as they are (each null when the step did not run).
Prints one JSON object: `note`, the note as data, and `markdown`, the same note as text. The verdict line is copied from
change-verdict and from nowhere else: the agent's text can say anything and the verdict line does not change (#147,
section 4). The agent's text is in the note only when the investigation's status is ok and the number check passed. For
any other status the note says the explanation was not kept, and names the parts the investigation could not read (#147
part 10c, CR8). The input may be UTF-8, or UTF-16 with a byte order mark. The output is
ASCII on every host. The contract is in README.md. Standard library only.

Exit codes: 0 when the note was written, 1 for bad input and for a crash.
"""
import json
import re
import sys
import unicodedata
from datetime import datetime, timezone

STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
INPUT_FIELDS = {"server", "as_of", "set", "gates", "verdict", "investigation", "number_check"}
VERDICT_OF_RULE = {"not_placed": "could not check", "gate_failed": "could not check", "restarted": "could not check",
                   "undecided": "could not check", "regression": "regression", "watch": "watch", "no_effect": "no effect"}
WINDOW_NAMES = ("baseline", "current", "confirm")
# The investigation output holds the tool results, which the step runner keeps at 100 levels or fewer, and the input adds a few levels
# around them: the limit of investigation-report (report.py), so an output the runner gave is never refused here for its depth.
MAX_DEPTH = 120
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"
READ_FAILURES = (OSError, ValueError, RecursionError)
MAX_UNSUPPORTED = 20
MAX_CODE = 400  # the longest text a code span of the note shows: the cut of the morning report's code()
# The naming of the parts an investigation could not read is the one of components/investigation-report (report.py): at most 10, and a
# part is named only when it is a tool of the step's own calls.
MAX_NAMED = 10
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
GENERIC_PART = "a part the agent named"
TOOL_STATUS_WORDS = ("unavailable", "not_collected", "precondition", "error", "invalid", "refused", "not_called")

SCOPE = ("Only server_config changes are judged. Database settings and trace flags are not, until PerformanceMonitor adds "
         "previous_capture_time to trace flag rows and captures database settings on a schedule.")
CPU_NOT_JUDGED = "CPU is not judged: the check has no percent unit, so no change in CPU is reported either way."
NO_START = ("The server start time was not read, so a restart is judged only from the rows: a setting that is not dynamic, "
            "or that says it needs a restart.")
# A UTC time as Lite writes a row time (no offset) or as change-verdict writes one (Z). Another offset is not read as a time.
TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)?", re.ASCII)


def utc_moment(text):
    """The moment of a UTC time with a Z, +00:00 or no offset, with the fraction cut to 6 digits. None when it is not one."""
    match = TIME.fullmatch(text) if isinstance(text, str) else None
    if not match:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    try:
        return datetime(year, month, day, hour, minute, second, int((match.group(7) or "0")[:6].ljust(6, "0")), tzinfo=timezone.utc)
    except ValueError:
        return None


def utc_text(moment):
    """A moment in the form of change-verdict: the fraction with no trailing zeros, and a Z."""
    # strftime("%Y") writes a year below 1000 with no leading zeros on Linux, which utc_moment then refuses: the year is written by hand (#123, PR 300).
    text = f"{moment.year:04d}" + moment.strftime("-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"


def shown(value):
    text = value if isinstance(value, str) else json.dumps(value)  # the input is at most MAX_DEPTH levels deep
    return text if len(text) <= 60 else text[:57] + "..."


def code(text):
    """The text on one line in a code span whose fence is longer than any run of backticks inside it, so that a name or a value from
    the collected data shows as text and never renders as a link, an image or HTML. A span cannot hold a line break: every control (Cc)
    or format (Cf) character, a NUL or a bidi override among them, becomes a space first, then every run of white space, a line feed
    included, becomes one space, and the text is cut to MAX_CODE characters, so the text cannot move a line of the note or reorder it.
    The same rule as the code() of the morning report, which a step of this folder does not import. A lone surrogate is left as it is:
    change-review-write-note writes it as an escape."""
    blanked = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in str(text))
    one = " ".join(blanked.split())[:MAX_CODE] or "(empty)"
    longest = max((len(run) for run in re.findall(r"`+", one)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if one.startswith("`") or one.endswith("`") else ""
    return f"{fence}{pad}{one}{pad}{fence}"


def fenced(lines):
    """The lines in a fenced block that is longer than any run of backticks inside them, so that text from the collected data or the agent
    is shown as text. The same rule as the fenced() of the morning report."""
    longest = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence, *lines, fence]


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def text_list(value):
    return isinstance(value, list) and all(isinstance(line, str) for line in value)


def verdict_ran(value):
    """A verdict that did not come with status ok is no verdict."""
    return value.get("status") == "ok"


def verdict_matches(word, rule):
    return VERDICT_OF_RULE.get(rule) == word


def gates_required(change):
    """Only a ready set of server_config has gates: a set of another source is not judged, so the sample reads and the gates are skipped for it."""
    return change["state"] == "ready" and change["source"] == "server_config"


def agent_allowed(verdict):
    """The verdict says whether an agent ran: it did not for a set that was not placed, a failed gate or a restart."""
    return verdict["continue"]


def page_shape(page):
    """The part of `page` that ties a note to its verdict: the server, the run time, the key and the gates that change-verdict read."""
    return (isinstance(page, dict) and all(isinstance(page.get(key), str) for key in ("server", "as_of", "change_key"))
            and (page.get("gates") is None or gates_shape(page.get("gates"))))


def read_verdict(value, problems):
    """The output of change-verdict, as far as the note reads it."""
    if not isinstance(value, dict):
        problems.append("verdict is not an object: the output of change-verdict")
        return None
    if not verdict_ran(value):
        problems.append(f"verdict has status {shown(value.get('status'))}: change-verdict gave no verdict, so there is nothing to write")
        return None
    word, rule = value.get("verdict"), value.get("rule")
    if not verdict_matches(word, rule):
        problems.append(f"verdict says {shown(word)} for the rule {shown(rule)}, which does not give that verdict")
        return None
    if not (text_list(value.get("reasons")) and isinstance(value.get("continue"), bool)):
        problems.append("verdict needs reasons (text) and a boolean continue")
        return None
    metrics = value.get("per_metric")
    if not (isinstance(metrics, list) and all(isinstance(one, dict) and isinstance(one.get("name"), str) and isinstance(one.get("judged"), bool)
                                              and isinstance(one.get("medians"), dict) and text_list(one.get("reasons")) for one in metrics)):
        problems.append("verdict.per_metric is not a list of metrics with a name, judged, medians and reasons")
        return None
    restart, listed = value.get("restart"), value.get("listed")
    if not (isinstance(restart, dict) and isinstance(listed, dict) and all(text_list(listed.get(key)) for key in ("watch", "improvement", "not_judged"))):
        problems.append("verdict needs restart and listed (watch, improvement, not_judged) as change-verdict writes them")
        return None
    if not page_shape(value.get("page")):
        problems.append("verdict.page needs server, as_of, change_key and gates as change-verdict writes them: the note is tied to the verdict by them")
        return None
    return value


def read_set(value, problems):
    if not isinstance(value, dict):
        problems.append("set is not an object")
        return None
    needed = {"change_key": str, "source": str, "change_time": str, "state": str, "rows": list, "windows": dict}
    for key, kind in needed.items():
        if not isinstance(value.get(key), kind):
            problems.append(f"set.{key} is missing or of another type")
    if any(not isinstance(value.get(key), kind) for key, kind in needed.items()):
        return None
    if not all(isinstance(row, dict) for row in value["rows"]):
        problems.append("set.rows is not a list of objects")
        return None
    return value


def gates_shape(value):
    return (isinstance(value, dict) and set(value) == {"baseline", "current_confirm"}
            and all(isinstance(g, dict) and g.get("status") in STATUS_WORDS and isinstance(g.get("continue"), bool) for g in value.values()))


def read_gates(value, change, problems):
    """The gates, when the step ran them. A set that was not placed has none."""
    if value is None:
        if gates_required(change):
            problems.append("gates is required for a ready set")
        return None
    if not gates_shape(value):
        problems.append("gates is not an object with baseline and current_confirm, each with a status word and a boolean continue")
        return None
    return value


def same_server(given, read):
    return given == read


def same_key(given, read):
    return given == read


def same_instant(given, read):
    """The run time of the note and the one change-verdict read are one moment, whatever the form: change-verdict writes it with a Z."""
    first, second = utc_moment(given), utc_moment(read)
    return first == second if first and second else given == read


def same_gates(given, read):
    def reduced(gates):
        return None if gates is None else {name: (gate["status"], gate["continue"]) for name, gate in gates.items()}
    return reduced(given) == reduced(read)


def tie_problems(server, as_of, change, gates, verdict):
    """A note is for the verdict it holds: the same server, run time and change, and the gates that change-verdict read."""
    page = verdict["page"]
    found = []
    if not same_server(server, page["server"]):
        found.append(f"server is {shown(server)}, and the verdict is for {shown(page['server'])}")
    if not same_key(change["change_key"], page["change_key"]):
        found.append(f"set.change_key is {shown(change['change_key'])}, and the verdict is for {shown(page['change_key'])}")
    if not same_instant(as_of, page["as_of"]):
        found.append(f"as_of is {shown(as_of)}, and the verdict was made at {shown(page['as_of'])}")
    if not same_gates(gates, page["gates"]):
        found.append("gates are not the gates that change-verdict read")
    return found


def fix_of(result, problems):
    """The text of the proposed fix: the `what` of the write-up's `fix`, or None when the write-up has none (#147 part 10c)."""
    fix = result.get("proposed_fix")
    if fix is None:
        return None
    if not isinstance(fix, dict):
        problems.append("investigation.result.proposed_fix is not an object or null")
        return None
    what = fix.get("what")
    if what is not None and not isinstance(what, str):
        problems.append("investigation.result.proposed_fix.what is not text or null")
    return what


def unread_parts(result, tool_data):
    """The parts the write-up says it could not read, as (name, tool status). A part is named only when it is a tool of the step's own
    calls: the name is the model's text, and any other name is shown as a generic one, as investigation-report does."""
    known = {one["tool"] for one in tool_data if isinstance(one, dict) and isinstance(one.get("tool"), str)} if isinstance(tool_data, list) else set()
    parts = result.get("could_not_check")
    found = []
    for item in parts if isinstance(parts, list) else []:
        if isinstance(item, dict) and isinstance(item.get("part"), str) and isinstance(item.get("tool_status"), str):
            name = item["part"] if item["part"] in known and TOOL_NAME.fullmatch(item["part"]) else GENERIC_PART
            found.append((name, item["tool_status"] if item["tool_status"] in TOOL_STATUS_WORDS else "error"))
    return found


def has_summary(result):
    """The write-up has summary text. A summary of blank space is no text, as investigation-report reads it: the note then says the agent
    gave no answer, not that an empty explanation was kept (#123 C84.1)."""
    return isinstance(result, dict) and isinstance(result.get("summary"), str) and bool(result["summary"].strip())


def blank_summary_of_unfinished(investigation, result):
    """A blank summary of an investigation that did not finish (a status word other than ok, such as error). The note says that the
    investigation did not finish and names the parts it could not read, as investigation-report does, and not that the agent gave no
    answer (#123, PR 300). A blank summary of status ok, and a result with no summary text at all, stay no answer."""
    return (isinstance(result, dict) and isinstance(result.get("summary"), str)
            and investigation.get("status") in STATUS_WORDS and investigation.get("status") != "ok")


def read_agent(investigation, number_check, verdict, problems):
    """The agent of the note, from the outputs of investigation-step and number-check as they are (null when a step did not run), as
    {summary, proposed_fix, number_check, status, unread}. It is None when no investigation ran or its answer has no summary text, unless
    the status says it did not finish (see blank_summary_of_unfinished). An answer with status `error` and a summary keeps the summary
    (#147 part 10c, rules that the change review driver held before)."""
    if investigation is None:
        return None
    if not isinstance(investigation, dict):
        problems.append("investigation is not an object: the output of investigation-step")
        return None
    result = investigation.get("result")
    if not has_summary(result) and not blank_summary_of_unfinished(investigation, result):
        return None
    if not agent_allowed(verdict):
        problems.append("investigation is given, and the verdict said no agent: a verdict that trusts no data is explained by nobody")
        return None
    status = investigation.get("status")
    if status not in STATUS_WORDS:
        problems.append("investigation.status is not a status word")
    check = number_check
    if check is not None:
        unsupported = check.get("unsupported", []) if isinstance(check, dict) else None
        if not (isinstance(check, dict) and check.get("status") in STATUS_WORDS and isinstance(check.get("continue"), bool)
                and isinstance(unsupported, list) and all(isinstance(one, dict) and isinstance(one.get("number"), str) for one in unsupported)):
            problems.append("number_check is not the output of number-check (status, continue, unsupported)")
    return {"summary": result["summary"], "proposed_fix": fix_of(result, problems), "number_check": check, "status": status,
            "unread": unread_parts(result, investigation.get("tool_data"))}


def investigation_finished(agent):
    """The investigation read every part it needed: its status is ok. Only then is the explanation kept (#147 part 10c, CR8)."""
    return agent.get("status") == "ok"


def explanation_kept(agent):
    return agent is not None and investigation_finished(agent) and number_check_passed(agent)


def number_check_passed(agent):
    """The same test as investigation-report: the check ran, said ok or empty, let the run continue and found no number missing."""
    check = agent.get("number_check")
    return bool(check) and check["status"] in ("ok", "empty") and check["continue"] is True and not check.get("unsupported")


def unsupported_numbers(agent):
    check = agent.get("number_check") or {}
    return [one["number"] for one in check.get("unsupported", [])][:MAX_UNSUPPORTED]


def previous_captures(change):
    """The previous capture times of the rows, each in the form of T (Lite writes them with no offset), earliest first. They are ordered by
    moment: as text, a time with a fraction sorts before the whole second it follows, because `.` comes before `Z` (#123 C22.4). A text
    that is no time comes last."""
    texts = {row["previous_capture_time"] for row in change["rows"] if isinstance(row.get("previous_capture_time"), str)}

    # The moments are sorted first and written after, so the order never depends on how a text is written (#123, PR 300). Two texts of
    # one moment are one moment.
    moments = sorted({utc_moment(text) for text in texts} - {None})
    return [utc_text(moment) for moment in moments] + sorted(text for text in texts if utc_moment(text) is None)


def scope_line():
    return SCOPE


def verdict_line(verdict, agent):
    """The verdict comes from change-verdict. The agent's text is not read for it."""
    return f"Verdict: {verdict['verdict']}"


def fmt(value):
    """A number as change-significance writes it in its own reasons: thousands separators, at most three decimals."""
    if abs(value) >= 1e15:
        return f"{value:.6g}"
    text = f"{value:,.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def number(value):
    return "not read" if value is None else fmt(value)


def metric_line(one):
    """One metric, with the medians, the change and the check's own reasons, as they are."""
    if not one["judged"]:
        return f"- {one['name']}: not judged ({one.get('status')}). " + " ".join(one["reasons"])
    medians = one["medians"]
    change = ""
    if is_number(one.get("change_absolute")):
        relative = one.get("change_relative")
        change = f" Change {'+' if one['change_absolute'] > 0 else ''}{fmt(one['change_absolute'])} ms" +(f", {relative * 100:+.1f}%" if is_number(relative) else "") + "."
    return (f"- {one['name']}: {one.get('decision')}. Medians: baseline {number(medians.get('baseline'))}, "
            f"current {number(medians.get('current'))}, confirm {number(medians.get('confirm'))} (ms per second).{change} " + " ".join(one["reasons"]))


def listed_lines(verdict):
    lines = []
    if verdict["listed"]["watch"]:
        lines.append("Also watch: " + ", ".join(verdict["listed"]["watch"]) + ".")
    if verdict["listed"]["improvement"]:
        lines.append("Improved: " + ", ".join(verdict["listed"]["improvement"]) + ".")
    return lines


def fix_lines(fix):
    return fenced(["Proposed fix (for a person, not run): " + fix]) if fix else []


def gate_lines(gates):
    if gates is None:
        return ["Gates: not run for this set."]
    return [f"Gate {name}: {gate['status']}." for name, gate in gates.items()]


def not_judged_lines(verdict):
    names = [f"Not judged: {name}." for name in verdict["listed"]["not_judged"]]
    return [CPU_NOT_JUDGED] + (fenced(names) if names else [])


def restart_lines(change, verdict):
    if not gates_required(change):  # a set that was not judged has no start time to report
        return []
    restart = verdict["restart"]
    if restart.get("server_start") is None and not restart.get("start_in_window"):
        return [NO_START]
    return []


def unread_line(unread):
    """The parts the investigation could not read, in the words of investigation-report's reason line."""
    names = ", ".join(f"{name} ({word})" for name, word in unread[:MAX_NAMED])
    if len(unread) > MAX_NAMED:
        names += f" and {len(unread) - MAX_NAMED} more"
    return f"These parts were not read: {names}."


def explanation(agent, verdict):
    """The agent's text when the investigation finished (status ok) and the number check passed. Otherwise a fixed text, and no
    proposed fix. An investigation that did not finish names the parts it could not read (CR8 on #147)."""
    if agent is None:
        if not verdict["continue"]:
            return ["No explanation was asked for: the data of this change cannot be trusted."], None
        return ["No explanation was written: the agent step gave no answer."], None
    if not investigation_finished(agent):
        lines = [f"The explanation was not kept: the investigation did not finish (status {agent['status']})."]
        return lines + ([unread_line(agent["unread"])] if agent["unread"] else []), None
    if number_check_passed(agent):
        return [agent["summary"]], agent.get("proposed_fix")
    if agent.get("number_check") is None:
        return ["The explanation was not kept: the number check did not run."], None
    numbers = unsupported_numbers(agent)
    why = ("these numbers are not in the data: " + ", ".join(numbers) + ".") if numbers else "it did not pass."
    return [f"The explanation was not kept: the number check failed, {why}"], None


def build(server, as_of, change, gates, verdict, agent):
    """The note as text. Whatever the collected data or the agent wrote (the server name, the names of waits, the rows, the summary and the
    fix) is in a code span or a fenced block, and a name that reaches the heading cannot add a line before the verdict line."""
    text, fix = explanation(agent, verdict)
    lines = [f"# Change review: {code(server)}, {change['source']} at {change['change_time']}", scope_line(), verdict_line(verdict, agent), ""]
    lines += fenced(["Why: " + " ".join(verdict["reasons"])])
    captures = previous_captures(change)
    details = [f"Key: {change['change_key']}", f"Run time: {as_of}", f"Changed at (T): {change['change_time']}",
               "Previous capture (P): " + (", ".join(captures) if captures else "none, so the change cannot be placed.")]
    details += [f"Window {name}: {change['windows'][name]['start']} to {change['windows'][name]['end']}" for name in WINDOW_NAMES if isinstance(change["windows"].get(name), dict)]
    details += [f"Row: {json.dumps(row, sort_keys=True)}" for row in change["rows"]]
    lines += ["", "## Change"] + fenced(details)
    lines += ["", "## Metrics"] + fenced(([metric_line(one) for one in verdict["per_metric"]] or ["No metric was read."]) + listed_lines(verdict))
    lines += ["", "## Gates and what was not judged"] + gate_lines(gates) + not_judged_lines(verdict) + restart_lines(change, verdict)
    lines += ["", "## Explanation"] + (fenced(text) if explanation_kept(agent) else text) + fix_lines(fix)
    note = {"server": server, "as_of": as_of, "change_key": change["change_key"], "source": change["source"], "change_time": change["change_time"],
            "previous_capture_times": captures, "windows": change["windows"], "rows": change["rows"], "verdict": verdict["verdict"], "rule": verdict["rule"],
            "reasons": verdict["reasons"], "per_metric": verdict["per_metric"], "restart": verdict["restart"], "gates": gates,
            "not_judged": [CPU_NOT_JUDGED] + verdict["listed"]["not_judged"],
            "explanation": {"kept": explanation_kept(agent), "text": "\n".join(text)},  # every line the markdown shows, not the first only (#147 part 10c, round 1)
            "proposed_fix": fix if fix else None}
    return note, "\n".join(lines) + "\n"


def failure(status, reasons):
    return {"status": status, "continue": False, "note": None, "markdown": None, "reasons": reasons}


def evaluate(document):
    if not isinstance(document, dict):
        return failure("precondition", ["the input is not an object"])
    problems = []
    for key in sorted(set(document) - INPUT_FIELDS):
        problems.append(f"the input has a field this step does not read: {shown(key)}")
    server, as_of = document.get("server"), document.get("as_of")
    for name, value in (("server", server), ("as_of", as_of)):
        if not (isinstance(value, str) and value):
            problems.append(f"{name} is not text")
    verdict = read_verdict(document.get("verdict"), problems)
    change = read_set(document.get("set"), problems)
    gates = read_gates(document.get("gates"), change, problems) if change else None
    agent = read_agent(document.get("investigation"), document.get("number_check"), verdict, problems) if verdict else None
    if verdict and change and not problems:
        problems.extend(tie_problems(server, as_of, change, gates, verdict))
    if problems:
        return failure("precondition", problems)
    note, markdown = build(server, as_of, change, gates, verdict, agent)
    return {"status": "ok", "continue": True, "note": note, "markdown": markdown,
            "reasons": [f"The note says {verdict['verdict']}, from rule {verdict['rule']} of change-verdict."]}


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def nested_deeper_than(value, limit):
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def read_input(argv, stdin):
    if len(argv) > 1:
        with open(argv[1], "rb") as handle:
            data = handle.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return json.loads(decode(data))


def write(out):
    """Write ASCII bytes, with \\u escapes for any other character, so no code page can change the output."""
    text = json.dumps(out, indent=2) + "\n"
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("ascii"))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(text)


def main(argv):
    try:
        document = read_input(argv, sys.stdin)
    except READ_FAILURES as problem:
        reason = TOO_DEEP if isinstance(problem, RecursionError) else f"the input could not be read as JSON: {problem.__class__.__name__}"
        write(failure("precondition", [reason]))
        return 1
    if nested_deeper_than(document, MAX_DEPTH):
        write(failure("precondition", [TOO_DEEP]))
        return 1
    try:
        out = evaluate(document)
    except Exception as problem:  # a crash never lets the run go on
        out = failure("error", [f"the step failed: {problem.__class__.__name__}"])
    write(out)
    return 0 if out.get("continue") is True else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
