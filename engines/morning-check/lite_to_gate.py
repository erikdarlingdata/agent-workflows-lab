"""Turns what Lite returned about collection, for one server, into the input of components/collection-health-gate.

    python engines/morning-check/lite_to_gate.py < input.json

Input (JSON object):
    server           the server name, as Lite knows it
    window_end       the end of the window, an ISO 8601 time. Lite's as_of parameter is this time.
    window_hours     the length of the window in whole hours. Lite's hours_back parameter is this number.
    as_of            when the run log was read, an ISO 8601 time (default: window_end)
    collectors       optional list of the collector names to expect. The default is expected_collectors of config.json.
    collection_logs  {collector: the answer of get_collection_log for that collector}
    schedules        {collector: the answer of get_collector_schedules for that collector and server}
    logs             instead of collection_logs (#168, GW17 of #148): the records that a for_each over the flat rows of
                     list_servers leaves, `[{"row": {server, display_name, collector}, "log": the answer of
                     read-collection-log}]`. workflows/morning-check.json gives each call only the records of its own server (a
                     `where` on row.server, #276). The step keeps the records whose row.server is its server
                     (by controls.name_key) and keys them by row.collector, so the gate_input is the one that
                     collection_logs gives for the same logs. Two records for one server and collector, or a list that is
                     not records, are a precondition. A log answer with no collection_log reads as a failed read.
                     `schedules`, when given, is used as it is. When it is absent the records' own `schedule` is read (GW18 of
                     #148: `{row, schedule, log}`, the get_collector_schedules answer of that row), by the same server filter
                     and key, and a kept record with no schedule is a precondition. logs and collection_logs together are a
                     precondition.

    display_name     optional, display_name of list_servers: Lite names the server by it in a collection log that has one, so
                     the summary below accepts a log for either name (as build_findings does).

Output: status, continue, server, gate_input (the body for the gate), log_controls, messages.
    log_controls  {window: {start, end}, collectors: {collector: summary}} (#276): the window it was computed for and the
                  summary of every collector in the server's logs, not only the ones in `collectors`. A summary is
                  {problem: null or {word, text}, not_success, successes, newest_success, longest_quiet_us}: the runs in the
                  window that did not succeed, the ones that did, the newest of those as a time or null, and the longest
                  stretch without one in whole microseconds (controls.log_summary). build_findings reads it, when it has no
                  `logs`, in the place of the whole logs, so that the loop of logs need not go into its input.
    ok            gate_input is ready and no read failed.
    the worst word of the read errors (precondition, error, unavailable or not_collected)
                  gate_input is ready and continue is still true, so the workflow calls the gate, which turns the
                  read errors in gate_input.read_errors into `unavailable`. A read that failed never reads as ok.
    precondition  the input is not valid, so there is no gate_input and continue is false.

Lite's token becomes [hidden], in any letter case, in Lite's text of a read error (#457). That text is the status and
the message of a get_collector_schedules envelope, and the message of a get_collection_log envelope. The status of a
get_collection_log envelope is written only when it is one of Lite's own words. The token step comes before the escapes
and the cut. The command line reads the token with the runner's token command, as read_collection_log reads it, for at
most mc_common.TOKEN_SECONDS. A token command that fails never stops the step, but the step then shows none of Lite's
text of a read error: each part of it becomes mc_common.NOT_SHOWN. The status words of Lite stay, and one more message
says that the token could not be read.
"""
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import controls  # noqa: E402
import claude_cli  # noqa: E402
import step_records  # noqa: E402


def effective_frequency(doc, server):
    """The frequency_minutes that applies to the server: its own schedule, else the fleet-wide row, else the shipped
    default. Lite lists only the rows that differ, so an empty list means the shipped default (code_default)."""
    entries = doc.get("overrides") if isinstance(doc.get("overrides"), list) else []
    # The schedule row of a server is matched as same_server matches names, by controls.name_key (field-1, finding 4 on #92).
    key = controls.name_key(server)
    own = [e for e in entries if isinstance(e, dict) and e.get("scope") == "server"
           and key is not None and controls.name_key(e.get("server")) == key]
    fleet = [e for e in entries if isinstance(e, dict) and e.get("scope") == "fleet-wide"]
    for row in own + fleet:
        return row.get("frequency_minutes"), row.get("enabled")
    code = doc.get("code_default")
    if isinstance(code, dict):
        return code.get("frequency_minutes"), code.get("enabled")
    return None, None


def word_of(status):
    """The status word for a read error, from the word Lite answered with. Lite's own refusals are `error` here."""
    if status in mc.WORST_FIRST:
        return status
    return "unavailable" if status == "empty" else "error"


def run_rows(source, page, window_start, token=""):
    """(runs, read_error or None) for one get_collection_log answer. A read error is (word, message). The token is hidden in
    Lite's message of an envelope (#457)."""
    try:
        doc = mc.unwrap(page)
    except (ValueError, TypeError, RecursionError):
        return [], ("error", "the answer of get_collection_log is not JSON")
    status = doc.get("status")
    if status in mc.NON_DATA:
        if status == "empty":
            # Lite's empty here means no runs in the window. It is never "clean", and the gate stops on it.
            hints = doc.get("hints")
            if isinstance(hints, dict) and hints.get("window_truncated") is True:
                # Lite held only part of the window, so no runs says nothing of the part it did not hold. This is the
                # word of the cut log below, as it is for answer_read of the step runner, which does not count such an
                # empty answer as read.
                return [], ("unavailable", "the run log was cut (window_truncated), so the oldest runs are missing")
            return [], None
        # Lite's message with each hidden character written as an escape, and cut at 200 after the escapes, so a line
        # break or a bidi override cannot reach the gate, the reason or the report raw (#405). The envelope of a failed
        # call of read_collection_log, and the isError text of an engine's Lite client, already hold escapes, so the cut
        # leaves out whole any escape that it would split.
        # The token step comes first (#457), and it hides every match, one inside an escape too (#574).
        message = mc.cut_whole_escapes(mc.shown(mc.hidden_token(mc.message_text(doc), token)), 200)
        return [], (word_of(status), f"get_collection_log answered {status}: {message}")
    rows = doc.get("runs")
    if not isinstance(rows, list):
        return [], ("error", "the answer of get_collection_log has no runs list")
    if doc.get("truncated") is True or doc.get("window_truncated") is True:
        # A newest-first page that was cut drops the oldest runs. Without this error that reads as a gap at the
        # window start and as not_collected, which is the wrong word.
        return [], ("unavailable", "the run log was cut (truncated or window_truncated), so the oldest runs are missing")
    runs = []
    for row in rows:
        if not isinstance(row, dict) or row.get("collector") == "collection_cycle":
            continue  # collection_cycle rows record skipped loop slots, they are not runs
        ran_at = mc.iso_z(mc.parse_time(row["collection_time"]))
        runs.append({"source": row["collector"], "ran_at": ran_at,
                     "succeeded": str(row.get("status", "")).strip().upper() == "SUCCESS"})
    return runs, None


def run(doc, config, token_reader=None):
    """token_reader takes no argument and gives Lite's token, or raises. The command line passes runner_token. Without one,
    no token is hidden, as for a test that calls run."""
    server = doc.get("server")
    if not isinstance(server, str) or not server.strip():
        return {"status": "precondition", "continue": False, "messages": ["server is required"]}
    try:
        start, end, as_of = mc.window_of(doc)
    except ValueError as e:
        return {"status": "precondition", "continue": False, "messages": [str(e)]}
    collectors = doc.get("collectors", config["expected_collectors"])
    logs, schedules = doc.get("collection_logs"), doc.get("schedules")
    if "logs" in doc:
        # The records that a for_each over the flat rows leaves (#168, GW17 on #148). The reader is the one of step_records,
        # so this step and the build step read the same records the same way. `schedules` stays its own input.
        if "collection_logs" in doc:
            return {"status": "precondition", "continue": False, "messages": ["give logs or collection_logs, not both"]}
        try:
            logs = step_records.collection_logs_of(doc["logs"], server)
            # GW18: with no `schedules` the records' own `schedule` is read (the file's log loop leaves it); a `schedules` that
            # is given is used as it is, as before.
            if "schedules" not in doc and logs is not None:
                schedules = step_records.schedules_of(doc["logs"], server)
        except (step_records.DuplicateRecord, step_records.MissingSchedule) as e:
            return {"status": "precondition", "continue": False, "messages": [str(e)]}
        if logs is None:
            return {"status": "precondition", "continue": False, "messages": ["logs must be a list of {row, log} records"]}
    if (not isinstance(collectors, list) or not collectors or not all(isinstance(c, str) and c for c in collectors)
            or not isinstance(logs, dict) or not isinstance(schedules, dict)):
        return {"status": "precondition", "continue": False,
                "messages": ["collectors must be a list of names, and collection_logs and schedules must be objects"]}
    if end > as_of:
        return {"status": "precondition", "continue": False, "messages": ["window_end is after as_of"]}

    token, token_messages = mc.lite_token(token_reader)
    expected, runs, read_errors, words, messages = [], [], [], [], []
    window_seconds = (end - start).total_seconds()

    def read_error(source, word, message):
        read_errors.append({"source": source, "message": message})
        words.append(word)

    for name in collectors:
        gap = None
        if name not in schedules:
            read_error(name, "unavailable", "no get_collector_schedules answer was given")
        else:
            try:
                sched = mc.unwrap(schedules[name])
            except (ValueError, TypeError, RecursionError):
                sched = {"status": "error", "message": "the answer is not JSON"}
            has_data = "overrides" in sched or "code_default" in sched
            if not has_data:
                # The status and the message as the envelope of get_collection_log gives them: escaped, the status cut
                # at 40 and the message at 200 after the escapes (field-1's reviews of PR 404).
                # The token step comes first in both (#457). A word of Lite stays as it is, and a status that is not
                # text gives "a status that is not text", never its repr (mc_common.status_text, #425).
                status = mc.status_text(sched["status"], token) if "status" in sched else "nothing usable"
                message = mc.cut_whole_escapes(mc.shown(mc.hidden_token(mc.message_text(sched), token)), 200)
                if "status" not in sched and not message:
                    # An empty schedule ({}) has no status and no message, so say what is missing instead of ending in a colon (#123, L2 of PR 315).
                    message = "the answer has no status, message, overrides or code_default"
                read_error(name, word_of(sched.get("status")), f"get_collector_schedules answered {status}: {message}")
            else:
                freq, enabled = effective_frequency(sched, server)
                if (isinstance(freq, bool) or not isinstance(freq, (int, float)) or not math.isfinite(freq)
                        or freq <= 0):
                    read_error(name, "unavailable", "frequency_minutes is not a number above 0, so no gap limit "
                               "can be set for this collector")
                else:
                    limit = round(freq * 60 * config["gap_factor"] + config["gap_slack_seconds"])
                    if limit >= window_seconds:
                        # One run in the window would pass the gate for a collector that may be silent for the whole
                        # window. The gate README says to list only sources that run in every window.
                        read_error(name, "unavailable", f"this collector runs less often than the window is long (its gap "
                                   f"limit of {limit} seconds is not shorter than the window of {round(window_seconds)} "
                                   "seconds), so leave it out of collectors")
                    else:
                        gap = limit
                if enabled is False:
                    messages.append(f"{name}: the schedule has this collector switched off")
        if gap is None:
            gap = round(config["default_frequency_minutes"] * 60 * config["gap_factor"] + config["gap_slack_seconds"])
        expected.append({"source": name, "max_gap_seconds": gap})

        if name not in logs:
            read_error(name, "unavailable", "no get_collection_log answer was given")
            continue
        try:
            rows, problem = run_rows(name, logs[name], start, token)
        except (KeyError, ValueError, TypeError) as e:
            rows, problem = [], ("error", f"a run row could not be read ({e.__class__.__name__})")
        runs.extend(rows)
        if problem:
            read_error(name, *problem)

    gate_input = {"window_start": mc.iso_z(start), "window_end": mc.iso_z(end), "as_of": mc.iso_z(as_of),
                  "expected": expected, "runs": runs, "read_errors": read_errors}
    messages.extend(f"{e['source']}: {e['message']}" for e in read_errors)
    messages.extend(token_messages)
    # The status is the worst word of the read errors, and ok only when there are none. continue stays true so that the
    # workflow still calls the gate, which turns the read errors into `unavailable` for the sources they name.
    # The summary of every collector's log, for build_findings to read in the place of the whole logs (#276). It is computed by
    # controls.log_controls, the function that build_findings uses on the logs, with the server name and display name of the
    # entry that build_findings makes, and the window of its reads.
    entry = {"server": server, "collection_logs": logs}
    if "display_name" in doc:
        entry["display_name"] = doc["display_name"]
    return {"status": mc.worst(words) or "ok", "continue": True, "server": server,
            "gate_input": gate_input, "log_controls": controls.log_controls(entry, (start, end)), "messages": messages}


def runner_token():
    """Lite's token, from the token command of the runner config, read by the runner's own reader as read_collection_log
    reads it, for at most mc_common.TOKEN_SECONDS (#457). A config file that STEP_RUNNER_CONFIG names and that is not there
    raises ConfigFileMissing, which mc_common.lite_token would show as "another error" (it names built-in classes only), so it
    is raised again as a RuntimeError with its own line (#687). That line holds the path and no token. The step still goes on."""
    try:
        config = claude_cli.load_config()
    except claude_cli.ConfigFileMissing as e:
        raise RuntimeError(str(e)) from None
    return claude_cli.read_token(config, timeout=mc.TOKEN_SECONDS)


if __name__ == "__main__":
    sys.exit(mc.main(lambda doc, config: run(doc, config, token_reader=runner_token)))
