"""The sample reads of one change set (#147 section 2, step 7, #191).

    python engines/change-review/cr_read_samples.py < input.json

Input (JSON object):
    server        the server name, as Lite knows it
    as_of         the end of the run window, an ISO 8601 time with an offset or Z
    window_hours  the length of the run window in whole hours (hours_back of every read: it must reach the start of the baseline)
    windows       {baseline, current, confirm}, each {start, end}, as change-candidates writes them for a ready set. Each time has an
                  offset or Z. The baseline and the span from the start of current to the end of confirm are whole hours: they are
                  the windows of the two gates.
    ledger_run_key, attempts, change_key
                  optional, and only together: the run key, the `attempts` of the answer of change-review-claim and the key of the
                  set. They let this step end the claim of a set it stops for a later run (see "read_failed" below).

Reads, all with server_name, hours_back and as_of: get_wait_stats (limit `wait_stats_limit` of config.json, above 3 so that a tie at
the cut is decided by name in change-samples), get_wait_trend for each of the top wait types (picked by change-samples' own rule),
get_query_store_duration_trend, get_server_properties (no hours_back or as_of: it gives the newest snapshot), then the whole log of
each collector of `sample_log_collectors` for each gate window with read_collection_log.run, and get_collector_schedules.

Output: status, lite_status, continue, outcome, server, answers, server_start, gate_entries, reasons.
    answers        {wait_stats, wait_trend {wait type: answer}, query_store_duration_trend}: the input of change-samples. A call that
                   failed is {status: error, message}. When get_wait_stats did not give data, or its rows cannot be read, no wait trend
                   is read and wait_trend is empty: change-samples gives that word to the metrics.
    server_start   `sqlserver_start_time` of get_server_properties as a UTC time with Z, or null when Lite does not give it, the call
                   failed or the value is not a time. Null is not a restart (CR12): change-verdict then judges a restart from the
                   rows alone. The reason is in `reasons`.
    gate_entries   {baseline, current_confirm}: the input of morning-check-lite-to-gate for each gate (server, window_end,
                   window_hours, collectors, collection_logs, schedules). The as_of is left out, so it is the end of the window and the
                   gate judges the window as it stood at its end.
    ok             every call answered. continue true.
    unavailable    a call of this step failed (not a word that Lite answered). While the set can still be read by a later run,
                   outcome read_failed and continue false: the set stops here, no model is called, no note is written, and with
                   ledger_run_key and attempts the step ends the claim with finish_step `failed`, so the next hourly run begins the
                   set again. On the last run in which the set is ready (the next run would find it too old) continue stays true:
                   change-samples and the gate give the word to the metric or the gate, and the note says it could not check. A
                   failure that a later run cannot change, such as a gate that judged the log of a window that is over, is not a
                   failed call of this step and is not retried. It is never ok.
    error          outcome ledger_failed, continue false: the claim could not be ended with finish_step `failed`.
    precondition   the input is not valid. Outcome bad_input, continue false.
    error          the client of Lite could not start. Outcome step_failed, continue false.
"""
import json
import sys
from datetime import timedelta

import cr_common as cr
import cr_ledger
import ledger_step
import mc_common as mc
import read_collection_log

sys.path.insert(0, str(cr.ROOT / "components" / "change-samples"))
sys.path.insert(0, str(cr.ROOT / "components" / "change-candidates"))
import change_candidates  # noqa: E402
import change_samples  # noqa: E402

# The number of wait types that change-samples judges: its own config, so the two never differ.
TOP_WAIT_TYPES = json.loads(open(change_samples.CONFIG_PATH, encoding="utf-8").read())["top_wait_types"]
SCHEDULES_TOOL = "get_collector_schedules"
WINDOW_NAMES = ("baseline", "current", "confirm")
# The flow runs every hour (`0 * * * *`, cr_run_window). A set is read again by the next run while change-candidates still calls it ready.
RUN_EVERY = timedelta(hours=1)


def read_windows(raw):
    """{name: (start, end)} as aware datetimes, or raises ValueError."""
    if not isinstance(raw, dict) or sorted(raw) != sorted(WINDOW_NAMES):
        raise ValueError("windows must be an object with baseline, current and confirm")
    out = {}
    for name in WINDOW_NAMES:
        one = raw[name]
        if not isinstance(one, dict) or sorted(one) != ["end", "start"]:
            raise ValueError(f"windows.{name} must be an object with start and end")
        start, end = mc.parse_time(one["start"], require_offset=True), mc.parse_time(one["end"], require_offset=True)
        if end <= start:
            raise ValueError(f"windows.{name} ends before it starts")
        out[name] = (start, end)
    return out


def whole_hours(start, end, name):
    seconds = (end - start).total_seconds()
    if seconds % 3600:
        raise ValueError(f"{name} must be a whole number of hours")
    return int(seconds // 3600)


def gate_windows(windows):
    """{gate: (window_end text, window_hours)} for the two gates of step 8: the baseline, and current plus confirm."""
    spans = {"baseline": (windows["baseline"][0], windows["baseline"][1]),
             "current_confirm": (windows["current"][0], windows["confirm"][1])}
    return {name: (mc.iso_z(end), whole_hours(start, end, f"the window of the {name} gate")) for name, (start, end) in spans.items()}


def server_start_of(answer):
    """(time text or None, reason or None) from the answer of get_server_properties."""
    status = answer.get("status")
    if status is not None:
        return None, f"get_server_properties answered {mc.shown(str(status), 40)}, so the start time is not known"
    value = answer.get("sqlserver_start_time")
    if value is None:
        return None, "get_server_properties gives no sqlserver_start_time, so the start time is not known"
    try:
        return mc.iso_z(mc.parse_time(value)), None
    except ValueError:
        return None, "sqlserver_start_time of get_server_properties is not a time, so the start time is not known"


def is_last_ready_run(as_of, windows):
    """True when the next run would find this set too old: no later run can read it again. The change time is the start of `current`."""
    return change_candidates.is_too_old(windows["current"][0], as_of + RUN_EVERY)


def run(doc, config, call=None, get_token=None, lite_config=None, settings=None):
    problem = cr.check_fields(doc, ("server", "as_of", "window_hours", "windows"), ("ledger_run_key", "attempts", "change_key"))
    if problem:
        return cr.bad_input(problem)
    if len({"ledger_run_key", "attempts", "change_key"} & set(doc)) not in (0, 3):
        return cr.bad_input("ledger_run_key, attempts and change_key go together")
    server, hours = doc["server"], doc["window_hours"]
    try:
        if not isinstance(server, str) or not server.strip():
            raise ValueError("server must be a server name")
        if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1:
            raise ValueError("window_hours must be a whole number of hours, 1 or more")
        as_of = mc.parse_time(doc["as_of"], require_offset=True)
        windows = read_windows(doc["windows"])
        gates = gate_windows(windows)
        if as_of - timedelta(hours=hours) > windows["baseline"][0]:
            raise ValueError("window_hours does not reach back to the start of the baseline window")
        if "ledger_run_key" in doc:
            ledger_step.check_value("ledger_run_key", doc["ledger_run_key"])
            cr_ledger.effect_key(doc["change_key"])
            if isinstance(doc["attempts"], bool) or not isinstance(doc["attempts"], int) or doc["attempts"] < 1:
                raise ValueError("attempts must be a whole number, 1 or more")
    except ValueError as e:
        return cr.bad_input(str(e))
    token, injected = "", call
    if call is None:
        try:
            call, token = cr.client(get_token, lite_config)
        except (RuntimeError, ValueError) as e:
            return cr.result("error", False, "step_failed", server=server, reasons=["Lite could not be reached: " + cr.setup_text(e)])
    reasons, failures = [], []
    base = {"server_name": server, "hours_back": hours, "as_of": doc["as_of"]}

    def read(name, arguments):
        answer, reason = cr.read_tool(name, arguments, call, token)
        if reason:
            reasons.append(reason)
            failures.append(name)
        return answer, reason

    wait_stats, _ = read("get_wait_stats", {**base, "limit": config["wait_stats_limit"]})
    waits = {}
    if wait_stats.get("status") is None:
        try:
            top = change_samples.top_wait_types(change_samples.read_wait_rows(wait_stats), TOP_WAIT_TYPES)
        except change_samples.Problem:
            top = []  # change-samples reads the same rows and says what is wrong with them
        for wait_type in top:
            waits[wait_type], _ = read("get_wait_trend", {**base, "wait_type": wait_type})
    query_store, _ = read("get_query_store_duration_trend", base)
    properties, failed = read("get_server_properties", {"server_name": server})
    start, why = (None, None) if failed else server_start_of(properties)
    if why:
        reasons.append(why)
    schedules = {}
    for collector in config["sample_log_collectors"]:
        schedules[collector], reason = read(SCHEDULES_TOOL, {"server_name": server, "collector_name": collector})
    log_config, entries = mc.load_config(), {}
    for gate, (end_text, window_hours) in gates.items():
        logs = {}
        for collector in config["sample_log_collectors"]:
            got = read_collection_log.run({"server": server, "collector": collector, "window_end": end_text, "window_hours": window_hours},
                                          log_config, call=injected, get_token=get_token, lite_config=lite_config)
            logs[collector] = got["collection_log"] if isinstance(got.get("collection_log"), dict) else \
                {"status": "error", "message": "the log of the collector was not read"}
        entries[gate] = {"server": server, "window_end": end_text, "window_hours": window_hours,
                         "collectors": list(config["sample_log_collectors"]), "collection_logs": logs, "schedules": schedules}
    if failures and not is_last_ready_run(as_of, windows):
        return retry_later(doc, server, failures, reasons, settings)
    word = "unavailable" if failures else "ok"
    return cr.result(word, True, None, server=server,
                     answers={"wait_stats": wait_stats, "wait_trend": waits, "query_store_duration_trend": query_store},
                     server_start=start, gate_entries=entries, reasons=reasons or [f"read the samples of {server}"])


def retry_later(doc, server, failures, reasons, settings):
    """A set whose read failed while a later run can still read it: no note and no model call, and the claim ends `failed` so that the
    next run begins it again. A note written now would finish the ledger step, and every later run would answer already_noted."""
    names = ", ".join(sorted(set(failures)))
    reasons = reasons + [f"{names} failed and a later run can read {server} again, so no note is written now"]
    if "ledger_run_key" not in doc:
        return cr.result("unavailable", False, "read_failed", server=server, reasons=reasons)
    effect = cr_ledger.effect_key(doc["change_key"])
    settings = settings if settings is not None else mc.load_runner_config()
    finished = ledger_step.effect_call({"effect_key": effect, "attempt": doc["attempts"], "step_status": "failed"}, "finish_step",
                                       doc["ledger_run_key"], settings)
    if finished.get("status") != "ok":
        word = finished["status"] if finished.get("status") in ledger_step.STATUS_WORDS else "error"
        return cr.result(word, False, "ledger_failed", server=server,
                         reasons=reasons + [f"finish_step failed for {effect} was not answered ok, so the claim stays started: {m}"
                                            for m in finished.get("messages", [])])
    return cr.result("unavailable", False, "read_failed", server=server, finish_step="failed", reasons=reasons)


if __name__ == "__main__":
    sys.exit(cr.main(run))
