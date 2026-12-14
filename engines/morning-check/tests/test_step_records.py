"""Test of step_records.py (#170): the build, history, report and approvals steps take the records a for_each leaves, and the shape
each takes today.

    python engines/morning-check/tests/test_step_records.py

The night is lab-night-1 of engines/lite-replay, read in this process the way the LangGraph wiring reads it: the reads of each server,
its collection logs, lite_to_gate and the collection health gate. The same night is then given to each step twice, as the entries that
the wiring builds today and as the records of #148 section 3's file (`{srv, gate, ...}` with the run-level `logs`, `{f, investigation, ...}`), and the two
outputs must be equal. PLANTS names, for each rule of step_records.py, a defect and the case that must catch it: a case that passes
with the rule broken proves nothing, so the last test fails when one does.
"""
import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
ROOT = cb.MC.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
sys.path.insert(0, str(ROOT / "components" / "collection-health-gate"))
import build_approvals  # noqa: E402
import build_findings  # noqa: E402
import controls  # noqa: E402
import finding_history_step  # noqa: E402
import gate  # noqa: E402
import lite_replay  # noqa: E402
import list_servers  # noqa: E402
import lite_to_gate  # noqa: E402
import mc_common  # noqa: E402
import read_collection_log  # noqa: E402
import step_records  # noqa: E402
import write_report  # noqa: E402

CONFIG = mc_common.load_config()
WINDOW_END, HOURS, KEY = "2026-01-15T06:00:00Z", 12, "2026-01-15T06Z"
NOW = "2026-01-15T07:00:00Z"
RUN_AT = "2026-01-15T07:00:01Z"
URL = "http://127.0.0.1:5678/webhook-waiting/1234"
FIX = {"what": "Read through an index.", "why": "It filters on OwnerUserId.", "how_to_test": "Compare the rows on a copy."}
NIGHTLY_RUN = datetime(2026, 1, 15, 7, 0, tzinfo=timezone.utc)


def setUpModule():
    global _clock
    _clock = mock.patch.object(controls, "now", lambda: NIGHTLY_RUN)
    _clock.start()


def tearDownModule():
    _clock.stop()


def envelope(out):
    """The answer of the step runner for an output: what a workflow file's `<id>` is."""
    return {"exit_code": 0 if out.get("continue") is True else 1, "status": out.get("status"), "continue": out.get("continue"),
            "output": out}


REPLAY = lite_replay.Replay("lab-night-1")


def tool(name, arguments):
    result = REPLAY.call(1, {"name": name, "arguments": arguments})["result"]
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return {"status": "error", "message": text}


def read_night():
    """(today's entries, the records of the same night, the lite_to_gate inputs of today's shape, the log records). The entries
    are what the list-servers step leaves, the records what the for_each of the file leaves for the same items, and
    the log records what the for_each over the flat rows of list-servers leaves, one for each row of every server."""
    listed = tool("list_servers", {})
    flat = list_servers.run({"list": listed}, CONFIG)
    # The records that the for_each over the flat rows of list-servers leaves (GW17 on #148), for every server.
    logs = []
    for row in flat["rows"]:
        log = read_collection_log.run({"server": row["server"], "collector": row["collector"], "window_end": WINDOW_END,
                                       "window_hours": HOURS}, CONFIG, call=tool)
        logs.append({"row": row, "log": envelope(log)})
    entries, records, inputs = [], [], []
    for item in flat["servers"]:
        server, display = item["server"], item["display_name"]
        entry = {"server": server, "display_name": display, "window_end": WINDOW_END, "window_hours": HOURS, "as_of": NOW,
                 "collectors": [], "collection_logs": {}, "schedules": {}}
        for record in logs:
            if record["row"]["server"] == server:
                entry["collection_logs"][record["row"]["collector"]] = record["log"]["output"]["collection_log"]
        for collector in CONFIG["expected_collectors"]:
            entry["collectors"].append(collector)
            entry["schedules"][collector] = tool("get_collector_schedules", {"server_name": server, "collector_name": collector})
        inputs.append(entry)
        to_gate = lite_to_gate.run(entry, CONFIG)
        verdict = gate.evaluate(to_gate["gate_input"])
        today = {"server": server, "display_name": display, "gate": verdict}
        record = {"srv": item, "to_gate": envelope(to_gate), "gate": envelope(verdict)}
        if verdict.get("continue") is True:
            window = {"server_name": server, "hours_back": HOURS, "as_of": WINDOW_END}
            reads = {"blocking": tool("get_blocked_process_reports", window), "deadlocks": tool("get_deadlocks", window),
                     "query_store": tool("get_query_store_regressions", {**window, "full_text": True}),
                     "server_config": tool("get_server_config", {"server_name": server}),
                     "query_store_health": tool("get_query_store_health", {"server_name": server})}
            today.update(reads, collection_logs=entry["collection_logs"])
            record.update(reads)
        entries.append(today)
        records.append(record)
    return entries, records, inputs, logs


ENTRIES, RECORDS, INPUTS, LOGS = read_night()


def entries():
    return copy.deepcopy(ENTRIES)


def records():
    """The records of the server loop in the shape of workflows/morning-check.json: no `logs` of their own (B1 of PR 201: the
    file runs the log loop once at run level and gives it to the step as `logs`)."""
    return copy.deepcopy(RECORDS)


def run_doc(recs, logs=None, **extra):
    """The input of build-findings in the file's shape: the server records and the run-level `logs` (LOGS unless given)."""
    return {"servers": recs, "logs": copy.deepcopy(LOGS) if logs is None else logs, "window_end": WINDOW_END,
            "window_hours": HOURS, **extra}


def gates_of(servers):
    return [{"server": s["server"], "gate": s["gate"]} for s in servers]


def build_of(servers):
    return build_findings.run({"servers": copy.deepcopy(servers), "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG)


BUILD = build_of(ENTRIES)


def investigations_today(build=None, null_number_check=False):
    out = []
    for f in (build or BUILD)["findings"]:
        inv = {"status": "ok", "continue": True, "tool_data_truncated": False,
               "result": {"summary": "The query used more CPU.", "evidence": [{"tool": "t", "field": "f", "value": "x"}],
                          "proposed_fix": FIX}}
        out.append({"finding_id": f["id"], "investigation": inv, "check_input": {"status": "ok", "continue": True},
                    "number_check": None if null_number_check else {"status": "ok", "continue": True}})
    return out


def investigations_records(today, build=None):
    by_id = {f["id"]: f for f in (build or BUILD)["findings"]}
    return [{"f": by_id[t["finding_id"]], "investigation": envelope(t["investigation"]),
             "check_input": envelope(t["check_input"]),
             "number_check": None if t["number_check"] is None else envelope(t["number_check"])} for t in today]


def differences(label, left, right):
    """A line for a pair of answers that are not equal, else nothing."""
    a, b = json.dumps(left, sort_keys=True, default=str), json.dumps(right, sort_keys=True, default=str)
    return [] if a == b else [f"{label}: today {a[:240]} / records {b[:240]}"]


def folder_free(answer, folder):
    return json.loads(json.dumps(answer).replace(json.dumps(str(folder))[1:-1], "<dir>"))


class Folder:
    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.config = copy.deepcopy(CONFIG)
        self.config["report_dir"] = str(self.dir / "reports")
        settings = self.dir / "fix-test.json"
        settings.write_text(json.dumps({"server": "test-instance", "database": "CopyDb", "copy_of": "StackOverflow2013",
                                        "approver_key_owner": "test.approver"}), encoding="utf-8")
        self.config["fix_test"]["settings_file"] = str(settings)

    def close(self):
        self._tmp.cleanup()


def twice(call):
    """The answer of call(folder) for two folders, with the folder left out of the text."""
    answers = []
    for _ in range(2):
        f = Folder()
        try:
            answers.append(folder_free(call(f), f.dir))
        finally:
            f.close()
    return answers


# ---- the cases: each gives a list of problems, empty when the case passes ----

def case_build_findings_night():
    today = build_of(ENTRIES)
    got = build_findings.run(run_doc(records()), CONFIG)
    problems = [] if today["findings"] and today["nothing_found"] else ["the night holds no finding or no clean read"]
    return problems + differences("build-findings on the night", today, got)


def case_build_findings_file_shape():
    """B1 of PR 201: the file's server records carry no logs, and build gets the run-level `logs`. The build of that shape equals the
    build of today's entries and of records that each carry the same logs, and a record's own `logs` wins over the run level."""
    today = build_of(ENTRIES)
    nested = records()
    for record in nested:
        record["logs"] = copy.deepcopy(LOGS)
    problems = []
    if any("logs" in r for r in records()):
        problems.append("the premise: a record of the file's shape holds logs")
    if not today["nothing_found"]:
        problems.append("the premise: the night holds no clean read, so the logs decide nothing")
    # With no `logs` at all, build reads the summary of each record's to_gate answer (#276), so the logs are unread only when the
    # records have no to_gate answer either.
    no_summary = [{k: v for k, v in r.items() if k != "to_gate"} for r in records()]
    unread = build_findings.run({"servers": no_summary, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG)
    if unread == today:
        problems.append("the premise: the build does not read collection logs")
    problems += differences("the summaries of to_gate in place of the logs", today, build_findings.run(
        {"servers": records(), "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG))
    problems += differences("the file's shape", today, build_findings.run(run_doc(records()), CONFIG))
    problems += differences("records that each carry the logs", today, build_findings.run(
        {"servers": nested, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG))
    problems += differences("own logs over the run level", today, build_findings.run(run_doc(nested, logs=[]), CONFIG))
    # #208: a record's own logs win over a run level that is not empty (here a list whose every log is null).
    nulled = copy.deepcopy(LOGS)
    for record in nulled:
        record["log"] = None
    problems += differences("own logs over a run level that is not empty", today, build_findings.run(run_doc(nested, logs=nulled), CONFIG))
    # #208: a server with no record in the run-level list gets no logs, not the logs of every server.
    gated = next(i for i, e in enumerate(ENTRIES) if e.get("collection_logs"))
    left = [r for r in LOGS if controls.name_key(r["row"]["server"]) != controls.name_key(ENTRIES[gated]["server"])]
    bare = entries()
    bare[gated]["collection_logs"] = {}
    want = build_of(bare)
    if want == today:
        problems.append("the premise: a server with no log records reads the same as one with its logs")
    problems += differences("a server with no record in the run level", want, build_findings.run(run_doc(records(), logs=left), CONFIG))
    return problems


def case_build_findings_null_read():
    recs = records()
    recs[0]["blocking"] = None
    today = entries()
    del today[0]["blocking"]
    want, got = build_of(today), build_findings.run(run_doc(recs), CONFIG)
    said = any("no get_blocked_process_reports answer was given" in m for m in got["messages"])
    return ([] if said else ["a null read is not a missing read"]) + differences("a null read", want, got)


def log_record(logs, server, collector):
    """The record of the flat log list (the run-level `logs`) for a server and a collector."""
    return next(r for r in logs if r["row"]["server"] == server and r["row"]["collector"] == collector)


def case_build_findings_null_log():
    """A log that is null, and one whose answer holds no collection_log (a step that stopped), are failed reads."""
    first, second = CONFIG["expected_collectors"][:2]
    server = ENTRIES[2]["server"]
    recs, logs = records(), copy.deepcopy(LOGS)
    log_record(logs, server, first)["log"] = None
    log_record(logs, server, second)["log"] = envelope({"status": "precondition", "continue": False, "messages": ["no server"]})
    today = entries()
    # The step that stopped said why (#192), so its message follows the sentence of failed_log, with the word error.
    # A null log has no line, so it gets NO_STOP_LINE.
    today[2]["collection_logs"][first] = {"status": "error", "message": step_records.NO_LOG + ": " + step_records.NO_STOP_LINE}
    today[2]["collection_logs"][second] = {"status": "error", "message": step_records.NO_LOG + ": no server"}
    problems = differences("a null log", build_of(today), build_findings.run(run_doc(recs, logs=logs), CONFIG))
    got = step_records.normalize({"servers": recs, "logs": logs})["servers"][2]["collection_logs"]
    return problems + differences("the failed reads", today[2]["collection_logs"], got)


def two_servers_doc():
    """Two server records and a log list that holds records of both, with one log for each, so that each record shows
    whose it is."""
    def rec(server, collector, mark):
        return {"row": {"server": server, "display_name": None, "collector": collector},
                "log": {"collection_log": {"runs": [], "mark": mark}}}
    logs = [rec("lab-b", "x", "b-x"), rec("lab-a", "y", "a-y"), rec("lab-a", "x", "a-x")]
    return {"servers": [{"srv": {"server": " Lab-A", "display_name": None}, "logs": logs},
                        {"srv": {"server": "lab-b", "display_name": None}, "logs": logs}]}


def case_logs_of_each_server():
    """Each record keeps the log records of its own server (by the name rule), keyed by collector, not by place."""
    got = [e.get("collection_logs") for e in step_records.normalize(two_servers_doc())["servers"]]
    want = [{"y": {"runs": [], "mark": "a-y"}, "x": {"runs": [], "mark": "a-x"}}, {"x": {"runs": [], "mark": "b-x"}}]
    return differences("the logs of each server", want, got)


def case_logs_two_records_for_one_collector():
    doc = two_servers_doc()
    for server in doc["servers"]:
        server["logs"].append({"row": {"server": "LAB-A", "display_name": None, "collector": "x"}, "log": None})
    problems = []
    if step_records.normalize(doc)["servers"] != doc["servers"]:
        problems.append("records with two logs for one server and collector were mapped")
    got = build_findings.run({**doc, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG)
    if got["status"] != "precondition" or got["continue"] is not False:
        problems.append(f"two records for one server and collector gave {got['status']}")
    reported = write_report.run({**report_doc([], []), "servers": doc["servers"]}, Folder().config)
    if reported.get("status") != "precondition":
        problems.append(f"write-report gave {reported.get('status')} for two records of one collector")
    return problems


def failed_logs_of(answers):
    """The collection_logs that normalize makes for one server whose log answers are `answers` (one for each collector x0, x1, ...)."""
    logs = [{"row": {"server": "lab-a", "display_name": None, "collector": f"x{n}"}, "log": answer}
            for n, answer in enumerate(answers)]
    got = step_records.normalize({"servers": [{"srv": {"server": "lab-a", "display_name": None}, "logs": logs}]})
    return got["servers"][0]["collection_logs"]


def case_logs_runner_refusal_says_why():
    """A log answer that gave no collection_log is failed_log's form (#192): the word error, whatever word the answer had,
    and "the log read gave no answer: " with the stop line, which is the refusal's text for a runner refusal (429: Lite was never
    called), the messages of the step joined, else the last line of stderr_tail, else the runner's error, in that order."""
    said = "step morning-check-read-collection-log is already running, the most at once is 2. Try again later"
    got = failed_logs_of([
        {"status": "unavailable", "continue": False, "error": said},
        {"exit_code": 1, "status": "precondition", "continue": False,
         "output": {"status": "precondition", "continue": False, "messages": ["no server", "again"]}},
        {"exit_code": 1, "status": "empty", "continue": False, "output": {"status": "empty", "messages": ["none"]}},
        {"exit_code": 1, "status": "error", "continue": False, "output": {"status": "error", "messages": ["a" + chr(0x202e) + "b"]}},
        {"exit_code": 1, "status": "error", "continue": False, "output": None, "error": "exited 1",
         "stderr_tail": "Traceback\n  File x\nValueError: bad\n\n"},
        {"exit_code": 1, "status": "error", "continue": False, "output": {"messages": ["from the step"]},
         "stderr_tail": "from stderr", "error": "from the runner"},
        {"status": "error", "continue": False, "error": "the runner timed out"},
        # #218: the item n8n leaves when its own call to the runner threw has an error object, and its message is the reason.
        {"error": {"message": "connect ECONNREFUSED"}},
        {"error": {"message": "  "}},
        {"error": {"code": 5}},
        {"error": {"message": 5}},
        {"error": "  ", "stderr_tail": " ", "output": {"messages": []}},
    ])
    lead = step_records.NO_LOG + ": "
    want = {"x0": {"status": "error", "message": lead + said}, "x1": {"status": "error", "message": lead + "no server; again"},
            "x2": {"status": "error", "message": lead + "none"}, "x3": {"status": "error", "message": lead + "a\\u202eb"},
            "x4": {"status": "error", "message": lead + "ValueError: bad"},
            "x5": {"status": "error", "message": lead + "from the step"},
            "x6": {"status": "error", "message": lead + "the runner timed out"},
            "x7": {"status": "error", "message": lead + "connect ECONNREFUSED"},
            "x8": {"status": "error", "message": lead + step_records.NO_STOP_LINE},
            "x9": {"status": "error", "message": lead + step_records.NO_STOP_LINE},
            "x10": {"status": "error", "message": lead + step_records.NO_STOP_LINE},
            "x11": {"status": "error", "message": lead + step_records.NO_STOP_LINE}}
    return differences("the reasons of the failed log reads", want, got)


def case_logs_message_is_not_cut():
    """failed_log does not cut its message: lite_to_gate hides the token first and cuts at 200 after (#192)."""
    long = "w" * 450
    got = failed_logs_of([{"exit_code": 1, "status": "error", "continue": False, "output": {"messages": [long]}}])
    return differences("a long message", {"x0": {"status": "error", "message": step_records.NO_LOG + ": " + long}}, got)


def case_logs_answer_with_no_message():
    """A log answer that says nothing (null, an object with no messages, text that is not an object, a blank message, an
    `empty` answer with no message) gets failed_log's text for a step that gave no line, and the word error, never the
    word of the answer (the ruling on #192: one text for one answer)."""
    fixed = {"status": "error", "message": "the log read gave no answer: the step stopped and gave no line that says why"}
    answers = [None, {"exit_code": 1, "status": "precondition", "continue": False, "output": {"messages": []}},
               "text", {"status": "error", "error": "  "},
               {"exit_code": 1, "status": "empty", "continue": False, "output": {"status": "empty", "messages": []}}]
    return differences("the answers with no message", {f"x{n}": fixed for n in range(len(answers))}, failed_logs_of(answers))


def case_logs_cross_lite_to_gate_and_normalize():
    """The flat rows of list-servers on the night, a record for each row with the log of the night, through lite-to-gate's `logs`
    and through normalize: the same gate, and the same input of build-findings, as today's collection_logs and schedules."""
    problems = []
    gated = []
    for doc, today in zip(INPUTS, ENTRIES):
        via = {k: v for k, v in doc.items() if k != "collection_logs"}
        via["logs"] = copy.deepcopy(LOGS)
        want, got = lite_to_gate.run(copy.deepcopy(doc), CONFIG), lite_to_gate.run(via, CONFIG)
        problems += differences(f"lite-to-gate for {doc['server']}", want, got)
        verdict = gate.evaluate(got["gate_input"])
        problems += differences(f"the gate for {doc['server']}", today["gate"], verdict)
        gated.append(verdict)
    recs = records()
    for record, verdict in zip(recs, gated):
        record["gate"] = envelope(verdict)
    normalized = step_records.normalize({"servers": recs, "logs": copy.deepcopy(LOGS)})["servers"]
    for today, entry in zip(ENTRIES, normalized):
        if "collection_logs" not in today:  # a server that did not pass the gate has none in today's entry; its logs are not read
            continue
        problems += differences(f"collection_logs of {today['server']}", today.get("collection_logs"), entry.get("collection_logs"))
    if not any(e.get("collection_logs") for e in ENTRIES):
        problems.append("the premise: the night holds no collection log")
    return problems + differences("the build-findings input", build_of(ENTRIES), build_findings.run(
        {"servers": normalized, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG))


def case_display_name_clash():
    """The display name of a record counts: one that is the name of another server is refused as it is for entries."""
    recs, today = records(), entries()
    clash = today[0]["server"]
    recs[1]["srv"]["display_name"] = clash
    today[1]["display_name"] = clash
    want = build_of(today)
    got = build_findings.run(run_doc(recs), CONFIG)
    problems = [] if want["status"] == "precondition" else [f"the premise: today's shape answers {want['status']}"]
    return problems + differences("a display name that is a server name", want, got)


def case_stand_in_without_a_servers_key():
    """With no `servers` key, a `listed` that stopped gives the stand-in, and one that went on or none adds no key (M2)."""
    stopped = envelope({"status": "error", "continue": False, "messages": ["list_servers answered error: no Lite"]})
    went_on = envelope({"status": "ok", "continue": True, "servers": [{"server": "lab-a"}]})
    problems = []
    got = step_records.normalize({"listed": stopped, "window_end": WINDOW_END})
    if [s.get("server") for s in got.get("servers") or []] != [step_records.STAND_IN]:
        problems.append("a document with no servers key and a stopped list got no stand-in")
    for doc in ({"listed": went_on}, {"listed": None}, {"window_end": WINDOW_END}):
        if "servers" in step_records.normalize(doc):
            problems.append(f"normalize added a servers key to {sorted(doc)}")
    return problems


def case_build_findings_stand_in():
    stopped = envelope({"status": "error", "continue": False, "messages": ["list_servers answered error: no Lite"]})
    stand_in = [{"server": "(server list)", "gate": {"status": "error", "continue": False,
                                                    "messages": ["list_servers answered error: no Lite"]}}]
    problems = []
    for empty in (None, [], {}):
        got = build_findings.run({"servers": empty, "listed": stopped, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG)
        problems += differences(f"the stand-in for {empty!r}", build_of(stand_in), got)
    return problems


def case_build_findings_empty_list():
    went_on = envelope({"status": "ok", "continue": True, "servers": [{"server": "lab-a"}]})
    problems = []
    for extra in ({}, {"listed": went_on}, {"listed": None}):
        got = build_findings.run({"servers": [], "window_end": WINDOW_END, "window_hours": HOURS, **extra}, CONFIG)
        if got["status"] != "precondition" or got["continue"] is not False:
            problems.append(f"an empty records list with {sorted(extra)} is {got['status']}")
        problems += differences("an empty list", build_findings.run({"servers": [], "window_end": WINDOW_END,
                                                                      "window_hours": HOURS}, CONFIG), got)
    return problems


def case_build_findings_neither_shape():
    problems = []
    for servers in ("lab-a", 7, [7], [{"x": 1}], [records()[0], "lab-b"], [{"srv": "lab-a"}], {"srv": {"server": "lab-a"}}):
        got = build_findings.run({"servers": servers, "window_end": WINDOW_END, "window_hours": HOURS}, CONFIG)
        if got["status"] != "precondition" or got["continue"] is not False:
            problems.append(f"{json.dumps(servers)[:60]} was not refused: {got['status']}")
    return problems


def case_non_list_values_stay():
    """L3 of field-2's review of PR 315: a servers, investigations or fix_tests that is not a list is left as it is, so the step
    that reads it refuses it with its own text. (build_findings_neither_shape cannot tell: a servers that became [] is refused too.)"""
    problems = []
    for key in ("servers", "investigations", "fix_tests"):
        for value in ("lab-a", 7, True, {"srv": {"server": "lab-a"}}):
            got = step_records.normalize({key: copy.deepcopy(value)})
            problems += differences(f"{key} that is {json.dumps(value)[:30]}", {key: value}, got)
    return problems


def case_today_shape_kept():
    """Today's shape reaches each step as it was: normalize gives an equal document, and the steps answer as before."""
    doc = {"servers": entries(), "investigations": investigations_today(), "fix_tests": [{"request_id": "r", "fix_test": None}],
           "variants_checks": {"a": {"status": "ok"}}, "build": BUILD, "history": None}
    return differences("normalize of today's shape", doc, step_records.normalize(copy.deepcopy(doc)))


def report_doc(servers, invs, history=None):
    return {"window_end": WINDOW_END, "window_hours": HOURS, "run_key": KEY, "run_at": RUN_AT, "servers": servers,
            "build": envelope(BUILD), "investigations": invs, "history": history}


def written(doc):
    def call(f):
        out = write_report.run(copy.deepcopy(doc), f.config)
        if out.get("status") != "ok":
            return out
        return {**out, "md": Path(out["md_path"]).read_text(encoding="utf-8"),
                "json": json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))}
    return twice(call)[0]


def case_write_report_night():
    today = written(report_doc(gates_of(ENTRIES), investigations_today()))
    got = written(report_doc(records(), investigations_records(investigations_today())))
    problems = [] if today.get("status") == "ok" and today.get("md") else [f"the premise: today's write is {today.get('status')}"]
    return problems + differences("write-report on the night", today, got)


def case_write_report_null_answer():
    today_invs = investigations_today(null_number_check=True)
    today = written(report_doc(gates_of(ENTRIES), today_invs))
    got = written(report_doc(records(), investigations_records(today_invs)))
    return differences("write-report with a null number check", today, got)


def case_write_report_stand_in():
    stopped = envelope({"status": "error", "continue": False, "messages": ["list_servers answered error: no Lite"]})
    stand_in = [{"server": "(server list)", "gate": {"status": "error", "continue": False,
                                                    "messages": ["list_servers answered error: no Lite"]}}]
    today = written({**report_doc(stand_in, []), "build": envelope(build_of(stand_in))})
    got = written({**report_doc([], []), "listed": stopped, "build": envelope(build_of(stand_in))})
    return differences("write-report with the stand-in server", today, got)


def case_write_report_empty_and_neither():
    problems = []
    for label, doc in (("empty servers", report_doc([], [])), ("servers of no shape", report_doc("lab-a", [])),
                       ("investigations of no shape", report_doc(gates_of(ENTRIES), "x")),
                       ("an investigation of no shape", report_doc(gates_of(ENTRIES), [{"f": 1}, 5]))):
        got = written(doc)
        if got.get("status") != "precondition":
            problems.append(f"{label} gave {got.get('status')}")
    return problems


def case_write_report_empty_investigations():
    same = [differences("no investigations", written(report_doc(gates_of(ENTRIES), [])),
                        written(report_doc(records(), [])))]
    return [p for part in same for p in part]


def case_fix_tests():
    approved = [{"request_id": "r1", "decision": "approved"}, {"request_id": "r2", "decision": "approved"}]
    fix = envelope({"status": "ok", "continue": True, "request_id": "r1"})
    today = [{"request_id": "r1", "fix_test": fix}, {"request_id": "r2", "fix_test": None}]
    recs = [{"a": approved[0], "fix_test": fix}, {"a": approved[1], "fix_test": None}]
    ids = {"r1", "r2"}
    problems = differences("fix_tests", write_report.fix_tests_by_id(today, ids),
                           write_report.fix_tests_by_id(step_records.normalize({"fix_tests": recs})["fix_tests"], ids))
    for neither in ("x", [{"a": 1}], [5]):
        _, found = write_report.fix_tests_by_id(step_records.normalize({"fix_tests": neither})["fix_tests"], ids)
        if not found:
            problems.append(f"fix_tests {neither!r} was accepted")
    return problems


def case_history_night():
    def stored(servers, invs):
        def call(f):
            return finding_history_step.run({"window_end": WINDOW_END, "servers": servers, "build": envelope(BUILD),
                                             "investigations": invs}, f.config)
        return twice(call)[0]
    today = stored(gates_of(ENTRIES), investigations_today())
    got = stored(records(), investigations_records(investigations_today()))
    problems = [] if today.get("stored") is True else [f"the premise: today's history is {today.get('status')} {today.get('messages')}"]
    problems += differences("finding-history on the night", today, got)
    nulls = investigations_today(null_number_check=True)
    return problems + differences("finding-history with a null answer", stored(gates_of(ENTRIES), nulls),
                                  stored(records(), investigations_records(nulls)))


def case_history_empty_and_neither():
    problems = []
    for servers in ([], "lab-a", [5]):
        def call(f):
            return finding_history_step.run({"window_end": WINDOW_END, "servers": servers, "build": envelope(BUILD),
                                             "investigations": []}, f.config)
        got = twice(call)[0]
        if got.get("status") != "precondition":
            problems.append(f"{servers!r} gave {got.get('status')}")
    return problems


def approvals_input(invs, checks):
    return {"build": envelope(BUILD), "investigations": invs, "run_key": KEY, "variants_checks": checks, "resume_url": URL,
            "now": NOW}


def passed_check(fid):
    return {"status": "ok", "continue": True, "reasons": [], "messages": [],
            "variants": [{"variant_name": "a", "variant_sql": "SELECT p.Id FROM dbo.Posts AS p /* a */", "why": "Test text."}]}


def approvals(command, doc):
    def call(f):
        return getattr(build_approvals, command)(copy.deepcopy(doc), f.config)
    return twice(call)[0]


def case_approvals_night():
    invs = investigations_today()
    fid = next(f["id"] for f in BUILD["findings"] if f["kind"] == "cpu_regression")
    today = approvals("build", approvals_input(invs, {fid: passed_check(fid)}))
    got = approvals("build", approvals_input(investigations_records(invs), {fid: envelope(passed_check(fid))}))
    problems = [] if today.get("status") == "ok" and today.get("requests") else [f"the premise: today's build is {today}"]
    problems += differences("build-approvals on the night", today, got)
    prep = {"build": envelope(BUILD), "investigations": invs, "run_key": KEY}
    prep_records = {**prep, "investigations": investigations_records(invs)}
    want = approvals("prepare", prep)
    problems += [] if want.get("variants_inputs") else ["the premise: prepare gives no input"]
    return problems + differences("variants-input on the night", want, approvals("prepare", prep_records))


def case_approvals_null_answers():
    invs = investigations_today(null_number_check=True)
    fid = next(f["id"] for f in BUILD["findings"] if f["kind"] == "cpu_regression")
    problems = differences("variants-input with a null number check", approvals("prepare", {"build": envelope(BUILD),
                           "investigations": invs, "run_key": KEY}),
                           approvals("prepare", {"build": envelope(BUILD), "run_key": KEY,
                                                 "investigations": investigations_records(invs)}))
    # A null check of the variants is the missing check of today: the finding gets no request, as when the key is absent.
    want = approvals("build", approvals_input(invs, {}))
    return problems + differences("a null variants check", want,
                                  approvals("build", approvals_input(investigations_records(invs), {fid: None})))


def case_approvals_empty_and_neither():
    problems = []
    for label, invs in (("an empty list", []), ("a string", "x"), ("a record of no shape", [{"f": "x"}]), ("a number", [5])):
        for command in ("prepare", "build"):
            doc = approvals_input(invs, {})
            if command == "prepare":
                doc = {k: v for k, v in doc.items() if k in ("build", "investigations", "run_key")}
            got = approvals(command, doc)
            if label == "an empty list":
                continue
            if got.get("status") not in ("precondition", "error") or got.get("continue") is not False:
                problems.append(f"{label} in {command} gave {got.get('status')}")
    got = approvals("build", {**approvals_input([], {}), "variants_checks": [1]})
    if got.get("status") != "precondition":
        problems.append("variants_checks that is a list was accepted")
    return problems


def case_logs_empty_value_is_a_read():
    """C31.1 and C41.1 on #123: a collection_log (or schedule) that the step gave empty was read. It stays as it is, and its own
    reader says what is wrong with it, instead of "the log read gave no answer". A null one is still no answer."""
    problems = []
    for empty in ({}, [], "", 0, False):
        logs = [{"row": {"server": "lab-a", "display_name": None, "collector": "x"}, "log": envelope({"collection_log": empty})}]
        got = step_records.collection_logs_of(logs, "lab-a")
        problems += differences(f"an empty collection_log {empty!r}", {"x": empty}, got)
        got = step_records.schedules_of([{**logs[0], "schedule": empty}], "lab-a")
        problems += differences(f"an empty schedule {empty!r}", {"x": empty}, got)
    nothing = step_records.collection_logs_of(
        [{"row": {"server": "lab-a", "display_name": None, "collector": "x"}, "log": envelope({"collection_log": None})}], "lab-a")
    problems += differences("a null collection_log", {"x": step_records.failed_log(envelope({"collection_log": None}))}, nothing)
    # The text a user reads: through lite_to_gate an empty schedule is "nothing usable" for its own collector.
    log = envelope({"collection_log": {"runs": []}})
    for empty in ({}, [], "", 0, False):
        out = lite_to_gate.run({"server": "lab-a", "window_end": WINDOW_END, "window_hours": HOURS, "as_of": NOW,
                                "collectors": ["x"], "logs": [{"row": {"server": "lab-a", "collector": "x"}, "schedule": empty,
                                                               "log": log}]}, CONFIG)
        said = [e["message"] for e in out["gate_input"]["read_errors"]]
        if len(said) != 1 or step_records.NO_LOG in said[0] or not said[0].startswith("get_collector_schedules answered "):
            problems.append(f"an empty schedule {empty!r} read as {said}")
    # And for an empty log (L1 of field-2's review of PR 315): the read error of the log is the one of its own reader, never NO_LOG.
    for empty in ({}, [], "", 0, False):
        schedule = {"overrides": [], "code_default": {"frequency_minutes": 5, "enabled": True}}
        out = lite_to_gate.run({"server": "lab-a", "window_end": WINDOW_END, "window_hours": HOURS, "as_of": NOW,
                                "collectors": ["x"], "logs": [{"row": {"server": "lab-a", "collector": "x"}, "schedule": schedule,
                                                               "log": envelope({"collection_log": empty})}]}, CONFIG)
        said = [e["message"] for e in out.get("gate_input", {}).get("read_errors", []) if "get_collection_log" in e["message"]]
        if len(said) != 1 or step_records.NO_LOG in said[0] or not said[0].startswith("the answer of get_collection_log "):
            problems.append(f"an empty collection_log {empty!r} read as {said}")
    return problems


def case_today_shape_wins_over_a_record():
    """An item that has the key of today's shape (`server`, `finding_id`, `request_id`) is read as it is, even when it also holds
    the loop's item (C16.1): the three guards of servers_of, investigations_of and fix_tests_of."""
    doc = {"servers": [{"server": "lab-a", "srv": {"server": "other"}, "gate": {"status": "ok"}}],
           "investigations": [{"finding_id": "f1", "f": {"id": "other"}, "investigation": None}],
           "fix_tests": [{"request_id": "r1", "a": {"request_id": "other"}, "fix_test": None}], "logs": []}
    return differences("items of both shapes", doc, step_records.normalize(copy.deepcopy(doc)))


def case_stand_in_messages():
    """The stand-in copies the messages of a stopped list when they are a list of text, else says NO_SERVERS (C16.1)."""
    problems = []
    for given, want in ((["a", "b"], ["a", "b"]), ([], [step_records.NO_SERVERS]), (["a", 5], [step_records.NO_SERVERS]),
                        ([5], [step_records.NO_SERVERS]), ("a", [step_records.NO_SERVERS]), (None, [step_records.NO_SERVERS])):
        got = step_records.stand_in_of(envelope({"status": "error", "continue": False, "messages": given}))
        problems += differences(f"messages {given!r}", {"server": step_records.STAND_IN, "gate": {
            "status": "error", "continue": False, "messages": want}}, got)
    return problems


def case_normalize_leaves_its_input():
    """normalize gives a copy: the document it was given is not changed (C16.1)."""
    doc = {"servers": records(), "logs": copy.deepcopy(LOGS), "investigations": [{"f": {"id": "f1"}, "investigation": None}],
           "fix_tests": [{"a": {"request_id": "r1"}, "fix_test": None}], "window_end": WINDOW_END}
    before = copy.deepcopy(doc)
    got = step_records.normalize(doc)
    problems = differences("the input after normalize", before, doc)
    if got is doc:
        problems.append("normalize gave back its input")
    return problems


CASES = {name[5:]: fn for name, fn in sorted(globals().items()) if name.startswith("case_")}


# ---- the planted defects: (rule, what went wrong, target in step_records, replacement, the case that must catch it) ----

def plant_entry_without_name(record, run_logs=None):
    entry = ORIGINAL["entry_of"](record, run_logs)
    entry["server"] = None
    return entry


def plant_entry_with_null_reads(record, run_logs=None):
    entry = ORIGINAL["entry_of"](record, run_logs)
    for key in step_records.READS:
        entry.setdefault(key, None)
    return entry


def plant_entry_without_logs(record, run_logs=None):
    entry = ORIGINAL["entry_of"](record, run_logs)
    entry.pop("collection_logs", None)
    return entry


def plant_logs_that_miss_the_error(logs, server):
    found = ORIGINAL["collection_logs_of"](logs, server)
    return {c: v for c, v in found.items() if v.get("status") != "error"} if isinstance(found, dict) else found


def logs_read_wrongly(logs, server, same=None, key=None, refuse_duplicates=True, failed=None, empty_is_none=False):
    """collection_logs_of with one rule broken: `same(row, server)` says whether a row is the server's, `key(row, place)` keys it,
    `failed(answer)` is the collection_log of an answer that gave none."""
    same = same or (lambda row, wanted: controls.name_key(row.get("server")) == controls.name_key(wanted))
    key = key or (lambda row, place: row.get("collector"))
    failed = failed or step_records.failed_log
    found = {}
    for place, record in enumerate(logs):
        if not same(record["row"], server):
            continue
        if refuse_duplicates and key(record["row"], place) in found:
            raise step_records.DuplicateRecord("twice")
        out = step_records.step_output(record.get("log"))
        given = out.get("collection_log") if isinstance(out, dict) else None
        given = (given or None) if empty_is_none else given
        found[key(record["row"], place)] = given if given is not None else failed(record.get("log"))
    return found


def plant_logs_with_empty_read_as_none(logs, server):
    """C31.1 and C41.1 on #123: the read before the fix, where an empty collection_log reads as no answer."""
    return logs_read_wrongly(logs, server, empty_is_none=True)


def plant_logs_with_the_fixed_sentence(logs, server):
    return logs_read_wrongly(logs, server, failed=lambda answer: {"status": "error", "message": step_records.NO_LOG})


def plant_logs_with_the_bare_sentence_for_no_line(logs, server):
    """The read before the ruling on #192 (L1): the stop line when there is one, the bare sentence when there is none."""
    def written(answer):
        return {"status": "error", "message": step_records.NO_LOG} if step_records.stop_line(answer) is None \
            else step_records.failed_log(answer)
    return logs_read_wrongly(logs, server, failed=written)


def plant_logs_without_a_message_say_nothing(logs, server):
    return logs_read_wrongly(logs, server, failed=lambda answer: {"status": "error", "message": ""})


def plant_logs_with_the_word_of_the_step(logs, server):
    def written(answer):
        got = step_records.failed_log(answer)
        word = answer.get("status") if isinstance(answer, dict) else None
        return {**got, "status": word} if isinstance(word, str) else got
    return logs_read_wrongly(logs, server, failed=written)


def plant_failed_log_cut_at_200(answer):
    got = ORIGINAL["failed_log"](answer)
    return {**got, "message": mc_common.cut_whole_escapes(got["message"], 200)}


def plant_logs_of_every_server(logs, server):
    return logs_read_wrongly(logs, server, same=lambda row, wanted: True, refuse_duplicates=False)


def plant_logs_server_as_written(logs, server):
    return logs_read_wrongly(logs, server, same=lambda row, wanted: row.get("server") == wanted)


def plant_logs_keyed_by_place(logs, server):
    return logs_read_wrongly(logs, server, key=lambda row, place: place)


def plant_logs_of_every_server_when_none_match(logs, server):
    """#208: a server that has no record in the list gets every record of it."""
    found = ORIGINAL["collection_logs_of"](logs, server)
    if isinstance(found, dict) and not found:
        return logs_read_wrongly(logs, server, same=lambda row, wanted: True, refuse_duplicates=False)
    return found


def plant_entry_run_level_wins(record, run_logs=None):
    """#208: a run-level list that is not empty is read in place of the record's own `logs`."""
    if isinstance(run_logs, list) and run_logs:
        record = {k: v for k, v in record.items() if k != "logs"}
    return ORIGINAL["entry_of"](record, run_logs)


def plant_logs_with_duplicates(logs, server):
    return logs_read_wrongly(logs, server, refuse_duplicates=False)


def plant_entry_without_display_name(record, run_logs=None):
    entry = ORIGINAL["entry_of"](record, run_logs)
    entry.pop("display_name", None)
    return entry


def plant_normalize_adds_a_servers_key(doc):
    out = ORIGINAL["normalize"](doc)
    if isinstance(out, dict):
        out.setdefault("servers", None)
    return out


def plant_normalize_maps_servers_only_with_the_key(doc):
    out = ORIGINAL["normalize"](doc)
    if isinstance(out, dict) and "servers" not in doc:
        out.pop("servers", None)
    return out


def plant_stand_in_always(listed):
    return {"server": step_records.STAND_IN, "gate": {"status": "error", "continue": False, "messages": ["x"]}}


def plant_no_stand_in(listed):
    return None


def plant_stand_in_with_status_of_the_list(listed):
    out = ORIGINAL["stand_in_of"](listed)
    if out:
        out["gate"]["status"] = "precondition"
    return out


def plant_servers_drop_the_run_level_logs(doc):
    """B1 of PR 201: the records are mapped, and the run-level `logs` of the document is not given to them."""
    servers = doc.get("servers")
    if isinstance(servers, list) and all(step_records.is_record(r, "srv") for r in servers):
        return [step_records.entry_of(r) for r in servers]
    return ORIGINAL["servers_of"](doc)


def plant_servers_drop_the_unreadable(doc):
    servers = doc.get("servers")
    if isinstance(servers, list):
        return [step_records.entry_of(r) for r in servers if step_records.is_record(r, "srv")]
    return ORIGINAL["servers_of"](doc)


def plant_servers_all_records(doc):
    servers = doc.get("servers")
    if isinstance(servers, list):
        return [step_records.entry_of(r) if "srv" in r else r for r in servers]
    return ORIGINAL["servers_of"](doc)


def plant_servers_non_list_is_empty(doc):
    """L3 of PR 315: a servers value that is not a list is turned into an empty list."""
    servers = doc.get("servers")
    if servers is not None and servers != {} and not isinstance(servers, list):
        return []
    return ORIGINAL["servers_of"](doc)


def plant_investigation_without_id(doc):
    return [{**r, "finding_id": None} if "finding_id" in r else r for r in ORIGINAL["investigations_of"](doc)]


def plant_fix_test_without_id(doc):
    return [{**r, "request_id": None} for r in ORIGINAL["fix_tests_of"](doc)]


def plant_fix_test_dropping_null(doc):
    return [r for r in ORIGINAL["fix_tests_of"](doc) if r.get("fix_test") is not None]


def plant_normalize_that_keeps_only_the_ids(doc):
    out = ORIGINAL["normalize"](doc)
    out["investigations"] = [{"finding_id": r.get("finding_id")} for r in out.get("investigations") or []]
    return out


def plant_servers_record_wins(doc):
    """C16.1: an item that holds `srv` is read as a record, though it also has `server` of today's shape."""
    servers = doc.get("servers")
    if isinstance(servers, list) and servers:
        return [step_records.entry_of(r, doc.get("logs")) if step_records.is_record(r, "srv") else r for r in servers]
    return ORIGINAL["servers_of"](doc)


def plant_investigations_record_wins(doc):
    invs = doc.get("investigations")
    if not isinstance(invs, list):
        return invs
    return [{"finding_id": r["f"].get("id"), "investigation": r.get("investigation"), "check_input": r.get("check_input"),
             "number_check": r.get("number_check")} if step_records.is_record(r, "f") else r for r in invs]


def plant_fix_tests_record_wins(doc):
    tests = doc.get("fix_tests")
    if not isinstance(tests, list):
        return tests
    return [{"request_id": r["a"].get("request_id"), "fix_test": r.get("fix_test")} if step_records.is_record(r, "a") else r
            for r in tests]


def plant_stand_in_copies_the_messages(listed):
    out = ORIGINAL["stand_in_of"](listed)
    answer = step_records.step_output(listed)
    if out and isinstance(answer, dict):
        out["gate"]["messages"] = answer.get("messages")
    return out


def plant_stand_in_says_only_the_fallback(listed):
    out = ORIGINAL["stand_in_of"](listed)
    if out:
        out["gate"]["messages"] = [step_records.NO_SERVERS]
    return out


def plant_stand_in_one_text_is_enough(listed):
    out = ORIGINAL["stand_in_of"](listed)
    answer = step_records.step_output(listed)
    given = answer.get("messages") if isinstance(answer, dict) else None
    if out and isinstance(given, list) and any(isinstance(m, str) for m in given):
        out["gate"]["messages"] = given
    return out


def plant_normalize_changes_its_input(doc):
    out = ORIGINAL["normalize"](doc)
    if isinstance(out, dict):
        doc.update(out)
    return out


ORIGINAL = {name: getattr(step_records, name) for name in ("entry_of", "collection_logs_of", "failed_log", "stand_in_of", "servers_of",
                                                           "investigations_of", "fix_tests_of", "normalize")}

PLANTS = [
    ("server-name", "the server name of a record is not read", "entry_of", plant_entry_without_name, "build_findings_night"),
    ("null-read-is-missing", "a null read is kept as an answer", "entry_of", plant_entry_with_null_reads, "build_findings_null_read"),
    ("display-name", "the display name of a record is not read", "entry_of", plant_entry_without_display_name,
     "display_name_clash"),
    ("logs-read", "the logs of a record are not read", "entry_of", plant_entry_without_logs, "build_findings_night"),
    ("logs-run-level", "the run-level logs of the document are not given to the records", "servers_of",
     plant_servers_drop_the_run_level_logs, "build_findings_file_shape"),
    ("logs-server-filter", "the logs of every server are kept", "collection_logs_of", plant_logs_of_every_server,
     "logs_of_each_server"),
    ("logs-no-record-no-logs", "a server with no record in the run-level list gets every server's logs", "collection_logs_of",
     plant_logs_of_every_server_when_none_match, "build_findings_file_shape"),
    ("logs-own-wins", "a run-level list that is not empty is read in place of the record's own logs", "entry_of",
     plant_entry_run_level_wins, "build_findings_file_shape"),
    ("logs-server-filter", "the server of a log record is compared as written", "collection_logs_of", plant_logs_server_as_written,
     "logs_of_each_server"),
    ("logs-collector-key", "the log records are keyed by their place, not by the collector", "collection_logs_of",
     plant_logs_keyed_by_place, "logs_of_each_server"),
    ("logs-duplicate-is-a-precondition", "two records for one server and collector are accepted", "collection_logs_of",
     plant_logs_with_duplicates, "logs_two_records_for_one_collector"),
    ("logs-cross-test", "the logs of a record are not read, as seen through lite-to-gate and normalize together", "entry_of",
     plant_entry_without_logs, "logs_cross_lite_to_gate_and_normalize"),
    ("null-log-is-an-error", "a log that gave no answer or no collection_log is left out", "collection_logs_of",
     plant_logs_that_miss_the_error, "build_findings_null_log"),
    ("failed-log-says-why", "a runner refusal or a stopped step reads as the fixed sentence", "collection_logs_of",
     plant_logs_with_the_fixed_sentence, "logs_runner_refusal_says_why"),
    ("failed-log-no-message", "an answer with no message gets no sentence", "collection_logs_of",
     plant_logs_without_a_message_say_nothing, "logs_answer_with_no_message"),
    ("failed-log-no-message", "an answer with no line gets the bare sentence, not the step's text", "collection_logs_of",
     plant_logs_with_the_bare_sentence_for_no_line, "logs_answer_with_no_message"),
    ("failed-log-no-message", "a null log gets the bare sentence, not the step's text", "collection_logs_of",
     plant_logs_with_the_bare_sentence_for_no_line, "build_findings_null_log"),
    ("failed-log-word", "the word of the step is written, so a 429 reads as its word", "collection_logs_of",
     plant_logs_with_the_word_of_the_step, "logs_runner_refusal_says_why"),
    ("failed-log-word", "the word of the step is written, so an empty answer with no message reads as Lite's empty",
     "collection_logs_of", plant_logs_with_the_word_of_the_step, "logs_answer_with_no_message"),
    ("failed-log-no-cut", "the message is cut at 200 before the token is hidden", "failed_log", plant_failed_log_cut_at_200,
     "logs_message_is_not_cut"),
    ("no-servers-key-added", "normalize adds a null servers key to a document that has none", "normalize",
     plant_normalize_adds_a_servers_key, "stand_in_without_a_servers_key"),
    ("stand-in-without-key", "the stand-in is made only when the document has a servers key", "normalize",
     plant_normalize_maps_servers_only_with_the_key, "stand_in_without_a_servers_key"),
    ("stand-in-server", "a list that held no server gets no stand-in", "stand_in_of", plant_no_stand_in, "build_findings_stand_in"),
    ("stand-in-server", "the stand-in of the report gate is not the same", "stand_in_of", plant_stand_in_with_status_of_the_list,
     "write_report_stand_in"),
    ("stand-in-only-when-stopped", "a list that went on gets the stand-in", "stand_in_of", plant_stand_in_always,
     "build_findings_empty_list"),
    ("neither-shape-refused", "a servers entry that is no record is dropped", "servers_of", plant_servers_drop_the_unreadable,
     "build_findings_neither_shape"),
    ("neither-shape-refused", "a record of a list is read whatever its item", "servers_of", plant_servers_all_records,
     "build_findings_neither_shape"),
    ("non-list-kept", "a servers value that is not a list is turned into an empty list", "servers_of",
     plant_servers_non_list_is_empty, "non_list_values_stay"),
    ("investigation-id", "the finding id of a record is not read", "investigations_of", plant_investigation_without_id,
     "write_report_night"),
    ("fix-test-id", "the request id of a record is not read", "fix_tests_of", plant_fix_test_without_id, "fix_tests"),
    ("fix-test-null", "a record whose fix test is null is dropped", "fix_tests_of", plant_fix_test_dropping_null, "fix_tests"),
    ("today-shape-kept", "the records are mapped and the shape of today is lost", "normalize", plant_normalize_that_keeps_only_the_ids,
     "today_shape_kept"),
    ("empty-read-is-a-read", "an empty collection_log or schedule reads as no answer", "collection_logs_of",
     plant_logs_with_empty_read_as_none, "logs_empty_value_is_a_read"),
    ("today-shape-wins", "an item with srv and server is read as a record", "servers_of", plant_servers_record_wins,
     "today_shape_wins_over_a_record"),
    ("today-shape-wins", "an item with f and finding_id is read as a record", "investigations_of", plant_investigations_record_wins,
     "today_shape_wins_over_a_record"),
    ("today-shape-wins", "an item with a and request_id is read as a record", "fix_tests_of", plant_fix_tests_record_wins,
     "today_shape_wins_over_a_record"),
    ("stand-in-messages", "the messages of the stopped list are copied whatever they hold", "stand_in_of",
     plant_stand_in_copies_the_messages, "stand_in_messages"),
    ("stand-in-messages", "the messages of the stopped list are never copied", "stand_in_of", plant_stand_in_says_only_the_fallback,
     "stand_in_messages"),
    ("stand-in-messages", "a list with one text among other values is copied", "stand_in_of", plant_stand_in_one_text_is_enough,
     "stand_in_messages"),
    ("normalize-copies", "normalize writes into the document it was given", "normalize", plant_normalize_changes_its_input,
     "normalize_leaves_its_input"),
]


def problems_of(case):
    try:
        return CASES[case]()
    except Exception as e:  # a plant that breaks the step is caught too
        return [f"{case} raised {e.__class__.__name__}: {str(e)[:120]}"]


class Cases(unittest.TestCase):
    def test_each_case_passes(self):
        for name in CASES:
            with self.subTest(case=name):
                self.assertEqual(CASES[name](), [])

    def test_each_rule_has_a_plant_and_each_plant_fails_its_case(self):
        for rule, description, target, replacement, case in PLANTS:
            with self.subTest(rule=rule, defect=description):
                self.assertEqual(problems_of(case), [], f"{case} fails before the plant")
                with mock.patch.object(step_records, target, replacement):
                    found = problems_of(case)
                self.assertTrue(found, f"the planted defect '{description}' passed {case}")
        self.assertEqual(sorted({rule for rule, *_ in PLANTS}), sorted({
            "server-name", "null-read-is-missing", "display-name", "logs-read", "logs-run-level", "logs-server-filter", "logs-no-record-no-logs", "logs-own-wins", "logs-collector-key",
            "logs-duplicate-is-a-precondition", "logs-cross-test", "null-log-is-an-error", "failed-log-says-why", "failed-log-no-message",
            "failed-log-word", "failed-log-no-cut", "no-servers-key-added",
            "stand-in-without-key", "stand-in-server", "stand-in-only-when-stopped", "neither-shape-refused", "non-list-kept", "investigation-id", "fix-test-id",
            "fix-test-null", "today-shape-kept", "empty-read-is-a-read", "today-shape-wins", "stand-in-messages", "normalize-copies"}))

    def test_a_step_that_reads_no_records_is_left_alone(self):
        self.assertEqual(step_records.normalize({"a": 1}), {"a": 1})
        self.assertIsNone(step_records.normalize(None))


if __name__ == "__main__":
    unittest.main()
