"""Turns the records a `for_each` leaves into the shape that the morning check steps read today (#170, part 2b of #148).

A `for_each` of a workflow file (#148 section 2) leaves one record for each item, in order: `{<as>: item, <id>: answer or null}`.
`key` keys the records by a path of the item, and `collect` keeps only one entry's answers. A step that reads such records calls
`normalize` first, so its logic reads one shape only, and the shape each step takes today stays valid: a value that is not records is
left as it is, and a value that holds a record of another shape reaches the step's own refusal.

    servers         records `{srv: {server, display_name}, logs, gate, blocking, deadlocks, query_store, server_config,
                    query_store_health}` become the entries `{server, display_name, gate, <the five reads>, collection_logs}`.
                    `logs` is the records of the collector loop, keyed by collector (or a list of `{c, log}`), and each `log` is
                    the answer of read-collection-log. An answer that is null (the item was skipped or stopped, rule 4) is left
                    out, so it reads as a missing answer, as an entry with no such key does today. With no records at all (null,
                    [] or {}) and a `listed` answer that did not go on, the list has the stand-in server `(server list)` whose
                    gate says what the list-servers step said, as each wiring makes it today.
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
from check_input import step_output  # noqa: E402

STAND_IN = "(server list)"
READS = ("blocking", "deadlocks", "query_store", "server_config", "query_store_health")
NO_LOG = "the log read gave no answer"
NO_SERVERS = "list_servers gave no servers"


def is_record(value, name):
    """True for a record of a loop whose item is named `name`: an object with that key holding an object, and not the
    shape of today (which has `server`, `finding_id` or `request_id` itself)."""
    return isinstance(value, dict) and isinstance(value.get(name), dict)


def collection_logs_of(logs):
    """{collector: collection_log} from the records of the collector loop. A log read that gave no answer is the error that
    lite_to_gate and build_findings read as a failed read."""
    if isinstance(logs, dict):
        pairs = list(logs.items())
    elif isinstance(logs, list):
        pairs = [(r.get("c"), r) for r in logs if isinstance(r, dict)]
    else:
        return None
    found = {}
    for collector, record in pairs:
        if not isinstance(collector, str):
            continue
        log = step_output(record.get("log")) if isinstance(record, dict) else None
        given = log.get("collection_log") if isinstance(log, dict) else None
        found[collector] = given or {"status": "error", "message": NO_LOG}
    return found


def entry_of(record):
    """The entry of today's shape for one record of the server loop."""
    item = record["srv"]
    entry = {"server": item.get("server")}
    if "display_name" in item:
        entry["display_name"] = item["display_name"]
    if "gate" in record:
        entry["gate"] = record["gate"]
    for key in READS:
        if record.get(key) is not None:
            entry[key] = record[key]
    logs = collection_logs_of(record.get("logs"))
    if logs is not None:
        entry["collection_logs"] = logs
    return entry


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
    return [entry_of(r) if is_record(r, "srv") and "server" not in r else r for r in servers]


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
        if key in doc or (key == "servers" and "listed" in doc):
            out[key] = convert(doc)
    return out
