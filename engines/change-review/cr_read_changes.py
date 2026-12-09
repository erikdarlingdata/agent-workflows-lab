"""The reads of one server for the change review (#147 section 2, step 3, #191).

    python engines/change-review/cr_read_changes.py < input.json

Input (JSON object):
    server        the server name, as Lite knows it
    as_of         the end of the run window, an ISO 8601 time with an offset or Z (the as_of of cr_run_window)
    window_hours  the length of the run window in whole hours, 1 or more (hours_back of every read)

The step calls get_server_config_changes, get_database_config_changes and get_trace_flag_changes with server_name, hours_back and
as_of, then reads the whole collection log of each collector of `change_log_collectors` (config.json) with read_collection_log.run
and the schedule of each with get_collector_schedules.

Output: status, lite_status, continue, outcome, server, answers, collection_logs, schedules, reasons.
    answers          {server_config, database_config, trace_flags}: the answer of each read as Lite wrote it, the input of
                     change-candidates. A call that failed is {status: error, message}.
    collection_logs  {collector: collection_log of read_collection_log}, the input of morning-check-lite-to-gate. A log that could
                     not be read whole is an envelope with a status word, as that step writes it.
    schedules        {collector: the answer of get_collector_schedules}, a call that failed being {status: error, message}.
    ok               every call answered. continue true.
    unavailable      a call failed. The envelope is in the answer it belongs to, and continue stays true: change-candidates and the
                     gate say what the failed read means ("could not check for changes", never "no change"). It is never ok.
    precondition     the input is not valid. Outcome bad_input, continue false.
    error            the client of Lite could not start (the token could not be read). Outcome changes_not_watched, continue false.
Nothing here decides that a change was or was not seen: the status words of Lite's answers are read by change-candidates.
"""
import sys

import cr_common as cr
import mc_common as mc
import read_collection_log

READS = (("server_config", "get_server_config_changes"), ("database_config", "get_database_config_changes"),
         ("trace_flags", "get_trace_flag_changes"))
SCHEDULES_TOOL = "get_collector_schedules"


def read_window(doc):
    """(as_of text, hours) or raises ValueError."""
    server, hours = doc["server"], doc["window_hours"]
    if not isinstance(server, str) or not server.strip():
        raise ValueError("server must be a server name")
    if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1:
        raise ValueError("window_hours must be a whole number of hours, 1 or more")
    mc.parse_time(doc["as_of"], require_offset=True)
    return doc["as_of"], hours


def run(doc, config, call=None, get_token=None, lite_config=None):
    problem = cr.check_fields(doc, ("server", "as_of", "window_hours"))
    if problem:
        return cr.bad_input(problem)
    try:
        as_of, hours = read_window(doc)
    except ValueError as e:
        return cr.bad_input(str(e))
    server, token = doc["server"], ""
    injected = call  # the tests give a call. In a run the log reader makes its own client, which hides the token in its own errors
    if call is None:
        try:
            call, token = cr.client(get_token, lite_config)
        except (RuntimeError, ValueError) as e:
            return cr.result("error", False, "changes_not_watched", server=server,
                             reasons=["Lite could not be reached: " + cr.setup_text(e)])
    reasons, answers, logs, schedules = [], {}, {}, {}
    for name, tool in READS:
        answers[name], reason = cr.read_tool(tool, {"server_name": server, "hours_back": hours, "as_of": as_of}, call, token)
        if reason:
            reasons.append(f"{name}: {reason}")
    log_config = mc.load_config()
    for collector in config["change_log_collectors"]:
        read = read_collection_log.run({"server": server, "collector": collector, "window_end": as_of, "window_hours": hours},
                                       log_config, call=injected, get_token=get_token, lite_config=lite_config)
        logs[collector] = read["collection_log"] if isinstance(read.get("collection_log"), dict) else \
            {"status": "error", "message": "the log of the collector was not read"}
        schedules[collector], reason = cr.read_tool(SCHEDULES_TOOL, {"server_name": server, "collector_name": collector}, call, token)
        if reason:
            reasons.append(f"{collector}: {reason}")
    word = "unavailable" if reasons else "ok"
    return cr.result(word, True, None, server=server, answers=answers, collection_logs=logs, schedules=schedules,
                     reasons=reasons or [f"read the changes of {server} and the logs of {len(logs)} collector(s)"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
