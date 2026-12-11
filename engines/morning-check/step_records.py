"""Turns the records a `for_each` leaves into the shape that the morning check steps read today (#170, part 2b of #148).

A `for_each` of a workflow file (#148 section 2) leaves one record for each item, in order: `{<as>: item, <id>: answer or null}`.
`key` keys the records by a path of the item, and `collect` keeps only one entry's answers. A step that reads such records calls
`normalize` first, so its logic reads one shape only, and the shape each step takes today stays valid: a value that is not records is
left as it is, and a value that holds a record of another shape reaches the step's own refusal.

    servers         records `{srv: {server, display_name}, logs, gate, blocking, deadlocks, query_store, server_config,
                    query_store_health}` become the entries `{server, display_name, gate, <the five reads>, collection_logs}`.
                    `logs` is on each record, or is the `logs` input of the step when a record has no `logs` key (the
                    workflow file runs the log loop once at run level, B1 of PR 201). It is the list that the loop over the
                    flat rows of list-servers leaves, as it leaves it (GW17 on #148):
                    `[{"row": {server, display_name, collector}, "log": the answer of read-collection-log}]`, for every
                    server (the file gives lite-to-gate only the records of its own server, a `where` on row.server, #276).
                    `collection_logs_of` keeps the records whose row.server is the server of the record (by
                    controls.name_key) and keys them by row.collector. lite-to-gate reads its `logs` input through the same
                    function. A `log` with no `collection_log` reads as a failed read that says why (#192: "the log read gave no answer: " and the
                    stop line of the answer, as LangGraph's step_stop_line writes it, with the word error; NO_STOP_LINE when the answer gives none). Two records for one server and
                    one collector are a precondition: the records are left as they are, so the step refuses them.
                    With no `logs` input at all (#276), and no `logs` in the record, each entry gets `log_controls`, the same name
                    in the `to_gate` answer of its record (the summary of its collection logs that lite_to_gate computed, read by
                    controls.summary_of in the place of the logs). A server whose `to_gate` gave none reads as a missing log.
                    Two records for one server and collector then stop only that server (its lite_to_gate step refuses them),
                    not the whole step.
                    An answer that is null (the item was skipped or stopped, rule 4) is left out, so it reads as a missing
                    answer, as an entry with no such key does today. With no records at all (null, [] or {}) and a `listed`
                    answer that did not go on, the list has the stand-in server `(server list)` whose gate says what the
                    list-servers step said, as each wiring makes it today. This is the one input whose answer changed (#170): the
                    steps refused it before, and a document with no `servers` key and a `listed` that went on gets no `servers` key.
    investigations  records `{f: finding, investigation, check_input, number_check}` become `{finding_id, investigation,
                    check_input, number_check}`, with the id of the finding. A null answer stays null.
    fix_tests       records `{a: approved item, fix_test}` become `{request_id, fix_test}`, with the request_id of the item.

`variants_checks` needs no mapping: `{finding_id: the answer of query-variants-check}` is what a keyed `for_each` with `collect` leaves,
and the readers take the whole answer of the runner or its output, with null as no check. A record whose id is not text is not
mapped: its entry has no id, and the step refuses it.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controls  # noqa: E402
import mc_common as mc  # noqa: E402
from check_input import step_output  # noqa: E402

STAND_IN = "(server list)"
READS = ("blocking", "deadlocks", "query_store", "server_config", "query_store_health")
NO_LOG = "the log read gave no answer"
# What LangGraph's step_stop_line writes when a stopped step gave no line (NO_STOP_LINE of engines/langgraph/morning_check.py,
# the ruling on #192: one text for one answer).
NO_STOP_LINE = "the step stopped and gave no line that says why"
NO_SERVERS = "list_servers gave no servers"


def is_record(value, name):
    """True for a record of a loop whose item is named `name`: an object with that key holding an object, and not the
    shape of today (which has `server`, `finding_id` or `request_id` itself)."""
    return isinstance(value, dict) and isinstance(value.get(name), dict)


class DuplicateRecord(ValueError):
    """Two records of the log loop for one server and one collector."""


def collection_logs_of(logs, server):
    """{collector: collection_log} of one server, from the records that a `for_each` over the flat rows of list_servers leaves
    (GW17 on #148): `[{"row": {server, display_name, collector}, "log": the answer of read-collection-log}]`, for every server.
    The records whose row.server is `server` (compared by controls.name_key) are kept, keyed by row.collector. A log answer
    that gave no collection_log is the error that lite_to_gate and build_findings read as a failed read. None when `logs` is
    not a list of such records. Two records for one server and one collector raise DuplicateRecord. lite_to_gate and
    normalize both read the records through this one function."""
    if not isinstance(logs, list) or not all(isinstance(r, dict) and isinstance(r.get("row"), dict) for r in logs):
        return None
    key = controls.name_key(server)
    found = {}
    for record in logs:
        row = record["row"]
        collector = row.get("collector")
        if key is None or controls.name_key(row.get("server")) != key or not isinstance(collector, str):
            continue
        if collector in found:
            raise DuplicateRecord("logs holds two records for one server and one collector")
        answer = record.get("log")
        log = step_output(answer)
        given = log.get("collection_log") if isinstance(log, dict) else None
        # An empty value that the step did give ({}, [], empty text, 0, false) was read: its own reader names what is wrong with
        # it (an empty schedule is "nothing usable", not "the log read gave no answer"). Only None is no answer (#123, C31.1).
        found[collector] = given if given is not None else failed_log(answer)
    return found


def failed_log(answer):
    """The collection_log that stands for a log answer that gave none (#192), in the form of LangGraph's step_stop_line (engines/langgraph/
    morning_check.py, the ruling on #192): the word `error`, whatever word the step answered with (an `empty` that carries no
    collection_log must never read as a clean log), and "the log read gave no answer: " with the stop line of the whole answer
    (stop_line), where a runner refusal such as a 429 gives its `error`. An answer with no line (null, not an object, no
    messages, no stderr_tail, no error) gives NO_STOP_LINE in the line's place, as step_stop_line does. The escapes are written and there is no cut:
    lite_to_gate hides the token in the message first and cuts at 200 after, when it reads the envelope (run_rows), as it
    does for every other message of a read error. A cut here would come before the hide, and a token that starts before
    character 200 and ends after it would be left as a prefix that no longer matches. The message is not hidden for the
    build step: entry_of puts it into collection_logs as it is, and nothing there reads the message, only the status."""
    line = stop_line(answer)
    word = "error"
    if line is None:
        line = NO_STOP_LINE
    return {"status": word, "message": f"{NO_LOG}: {mc.shown(line)}"}


def stop_line(answer):
    """The line that says why a step stopped, from the whole answer of the runner, or None when the answer gives none. It reads
    the answer as LangGraph does (engines/langgraph/morning_check.py step_stop_line, #702): the messages of the step's
    output joined with "; ", else the last line of stderr_tail that is not blank (a step that wrote no JSON), else the
    runner's `error`. A test of the LangGraph engine compares the two at run time."""
    if not isinstance(answer, dict):
        return None
    output = answer.get("output")
    said = output.get("messages") if isinstance(output, dict) else None
    lines = [m for m in said if isinstance(m, str) and m.strip()] if isinstance(said, list) else []
    if lines:
        return "; ".join(lines)
    tail = answer.get("stderr_tail")
    lines = [line for line in tail.splitlines() if line.strip()] if isinstance(tail, str) else []
    if lines:
        return lines[-1]
    # An `error` that is an object gives its `message` (#218): the item n8n leaves when its own call to the runner threw is
    # {error: {message}}, and a runner that was down or a call that timed out would lose its reason otherwise.
    error = answer.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    if isinstance(error, str) and error.strip():
        return error
    return None


class MissingSchedule(ValueError):
    """A record of the log loop that leaves no `schedule` of its own (GW18 on #148)."""


NO_SCHEDULE = {"no_schedule": True}


def schedules_of(logs, server):
    """{collector: the get_collector_schedules answer} of one server, from the `schedule` of the same records as
    collection_logs_of reads (GW18 on #148: the log loop of a workflow file leaves `{row, schedule, log}`, since a file has no
    way to build the `schedules` map). It reads the records through collection_logs_of, with each `schedule` put where the log
    goes, so the records of the server are kept and keyed by one rule (row.server by controls.name_key, keyed by row.collector),
    a duplicate raises DuplicateRecord, and None means `logs` is not a list of records. A kept record whose `schedule` is
    missing or null raises MissingSchedule."""
    if not isinstance(logs, list):
        return None
    as_logs = [{**r, "log": {"collection_log": NO_SCHEDULE if r.get("schedule") is None else r["schedule"]}}
               if isinstance(r, dict) else r for r in logs]
    found = collection_logs_of(as_logs, server)
    if found is not None and any(v is NO_SCHEDULE for v in found.values()):
        raise MissingSchedule("a record of logs has no schedule, and schedules was not given")
    return found


def entry_of(record, run_logs=None):
    """The entry of today's shape for one record of the server loop. A record with no `logs` key of its own reads the run-level
    `run_logs` (the `logs` input of the step: the workflow file runs the log loop once, before the server loop, so its records
    are not nested in the server records, B1 of PR 201 on #148), filtered to the server of the record."""
    item = record["srv"]
    entry = {"server": item.get("server")}
    if "display_name" in item:
        entry["display_name"] = item["display_name"]
    if "gate" in record:
        entry["gate"] = record["gate"]
    for key in READS:
        if record.get(key) is not None:
            entry[key] = record[key]
    logs = collection_logs_of(record["logs"] if "logs" in record else run_logs, item.get("server"))
    if logs is not None:
        entry["collection_logs"] = logs
    return entry


def with_log_controls(entry, record):
    """The entry with the `log_controls` of the record's own `to_gate` output, for a step that has no `logs` at all (#276): the
    summary that lite_to_gate computed for this server, which controls.summary_of reads in the place of the collection logs. The
    entry is left as it is when it has collection_logs, when the record has `logs` of its own, or when the record has no `to_gate`
    answer or one that gave no `log_controls`: the control then says that no collection log was given, as it does today."""
    if "collection_logs" in entry or "logs" in record:
        return entry
    answer = step_output(record.get("to_gate"))
    stored = answer.get("log_controls") if isinstance(answer, dict) else None
    return entry if stored is None else {**entry, "log_controls": stored}


def stand_in_of(listed):
    """The one entry for a list that holds no server, or None when `listed` is not an answer that stopped. It says what the
    list-servers step said, and a message that is not text is not copied."""
    answer = step_output(listed)
    if not isinstance(answer, dict) or answer.get("continue") is True:
        return None
    given = answer.get("messages")
    messages = given if isinstance(given, list) and given and all(isinstance(m, str) for m in given) else [NO_SERVERS]
    return {"server": STAND_IN, "gate": {"status": "error", "continue": False, "messages": messages}}


def servers_of(doc):
    servers = doc.get("servers")
    if servers is None or servers == [] or servers == {}:
        stand_in = stand_in_of(doc.get("listed"))
        return [stand_in] if stand_in else servers
    if not isinstance(servers, list):
        return servers
    try:
        run_logs = doc.get("logs")
        entries = [entry_of(r, run_logs) if is_record(r, "srv") and "server" not in r else r for r in servers]
        if "logs" in doc:
            return entries
        # No `logs` at all: each server's own summary of its logs stands in for them (#276).
        return [with_log_controls(e, r) if e is not r else e for e, r in zip(entries, servers)]
    except DuplicateRecord:
        # The records stay as they are, so the step refuses them as a precondition, as it refuses a record of another shape.
        return servers


def investigations_of(doc):
    invs = doc.get("investigations")
    if not isinstance(invs, list):
        return invs
    mapped = []
    for r in invs:
        if is_record(r, "f") and "finding_id" not in r:
            r = {"finding_id": r["f"].get("id"), "investigation": r.get("investigation"),
                 "check_input": r.get("check_input"), "number_check": r.get("number_check")}
        mapped.append(r)
    return mapped


def fix_tests_of(doc):
    tests = doc.get("fix_tests")
    if not isinstance(tests, list):
        return tests
    return [{"request_id": r["a"].get("request_id"), "fix_test": r.get("fix_test")}
            if is_record(r, "a") and "request_id" not in r else r for r in tests]


def normalize(doc):
    """A copy of the input with the records of `servers`, `investigations` and `fix_tests` in the shape of today. A document that is
    not an object, or has none of the three, comes back as it is."""
    if not isinstance(doc, dict):
        return doc
    out = dict(doc)
    for key, convert in (("servers", servers_of), ("investigations", investigations_of), ("fix_tests", fix_tests_of)):
        value = convert(doc)
        # A document with no such key gets one only for the stand-in, never a null (M2 of PR 172).
        if key in doc or value is not None:
            out[key] = value
    return out
