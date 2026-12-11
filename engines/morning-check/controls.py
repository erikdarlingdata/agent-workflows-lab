"""Builds the control of components/clean-result-control for one read of Lite, and asks the check about it.

An empty read of Lite is the same answer for a quiet night and for a night Lite could not see. This module collects the
proof from what Lite already holds, so that build_findings can call an empty read clean only when the check says so.

    control = what Lite says about the same window as the read
    verdict = clean_result_control.check({"result": ..., "control": ..., "max_lag_minutes": ...})

Where each control field comes from (Lite's own answers, no new per-minute read):
    activity_in_window, longest_quiet_minutes, newest_kept
                    the successful runs of the collector of the category, in the collection log that read_collection_log
                    already paged for the gate. A run in the window that is not a success (skipped, failed, no
                    permission, abandoned) is a gap: it goes in `error` and the category is not_collected. The log is read
                    through its summary (log_summary): lite_to_gate computes it for each server and gives it as
                    `log_controls`, and build_findings reads that when it has no logs (#276).
    oldest_kept     the `effective_start` of the read: at the top level of a read with rows, in `hints` of an empty read.
    reachable, can_read
                    the status word of the read: unavailable is not reachable, precondition cannot read.
    collecting      blocking: the collector succeeded in the window and `blocked process threshold (s)` of
                    get_server_config is above 0, read no later than read_too_late allows. The read time is `captured_at`
                    of the get_server_config answer when it has one (the recorded Lite of engines/lite-replay gives the
                    read time of its night), else the clock of the step. deadlocks: the collector succeeded in the window.
                    Query Store: at least one database of the newest get_query_store_health snapshot is READ_WRITE, none
                    has state_matches_desired false, and the snapshot is newer than the window end minus max_lag_minutes.
    instance        a control answer that names a server must name the server of the entry, by `server` or by
                    `display_name` (compared with no spaces at the ends and case folded).
    expected_instance
                    not given: the Lite store of a server holds only that server.

What this cannot see is in the README, under "What the clean-result control cannot see".

Python 3.10 or later, standard library only.
"""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "components" / "clean-result-control"))
import mc_common as mc  # noqa: E402
import clean_result_control  # noqa: E402

THRESHOLD_SETTING = "blocked process threshold (s)"
LATE_STATE = "the state was read after the window"
EARLY_STATE = "the state was read before the window"
BAD_READ_TIME = "get_server_config has a captured_at that is not an ISO 8601 time"
BAD_SNAPSHOT_TIME = "get_query_store_health has no readable captured_at"


class ControlProblem(Exception):
    """A control read that Lite did not give, or gave in a shape this module cannot use. `word` is the status word
    that the category gets in could_not_check."""

    def __init__(self, word, text, gap=False):
        super().__init__(text)
        self.word = word
        self.text = text
        # A gap is not a failed control: the control worked and found that the window was not fully collected.
        self.gap = gap


def name_key(name):
    """A server name in the form in which two names are compared: no spaces at the ends, and case folded. casefold, not
    lower: it also joins the forms that lower keeps apart, such as ß and ss. None for a name that is not text or is blank.
    A null display name (Lite's list_servers gives null for a server with none) is no name."""
    return name.strip().casefold() if isinstance(name, str) and name.strip() else None


def entry_names(entry):
    """The names that a control answer can give for the server of the entry: its server name and its display name."""
    return {key for key in (name_key(entry.get(k)) for k in ("server", "display_name")) if key is not None}


def same_server(entry, doc, what):
    """A control answer that names a server must name the server of the entry, by its server name or its display name:
    Lite writes `server` of get_server_config and get_query_store_health from the display name when the server has one.
    The control reads are separate calls, so an engine that pairs them wrongly would turn the controls of one server into
    the proof of another. Compared by name_key. A blank name matches nothing, and a null display name is no name. An
    answer that names its server with something other than text names no server that can be checked, so it is for
    another server too (field-1, finding 3 on #92)."""
    named = doc.get("server")
    if named is not None and name_key(named) not in entry_names(entry):
        raise ControlProblem("error", f"{what} is for another server")


def read_doc(entry, key, tool, token=""):
    """Lite's answer for one control read as a dict, or a ControlProblem when it was not given or is not data. `token` is
    Lite's token, which is hidden in a status word that Lite does not use (#457)."""
    if key not in entry or entry[key] is None:
        raise ControlProblem("precondition", f"no {tool} answer was given")
    try:
        doc = mc.unwrap(entry[key])
    except (ValueError, TypeError, RecursionError):
        raise ControlProblem("error", f"the answer of {tool} is not JSON") from None
    status = doc.get("status")
    if status is not None:
        word = status if status in mc.WORST_FIRST else "error"
        # A status word that Lite does not use is Lite's text, so it gets the token step first, then the escapes, cut at
        # 40 after them, as classify writes one (mc_common.status_text). The reason of build_findings holds Lite's text
        # with its escapes written (field-1's review of PR 404), and never the token (#457). The cut leaves out whole an
        # escape that the text already held as well. A status that is not text gives "<tool> answered a status that is
        # not text", never its repr (#425).
        raise ControlProblem(word, f"{tool} answered {mc.status_text(status, token)}")
    same_server(entry, doc, f"the answer of {tool}")
    return doc


def collector_runs(entry, collector, window):
    """(success times sorted oldest first, number of runs that are not a success) of the collector's runs inside the window,
    from the paged collection log of the entry."""
    logs = entry.get("collection_logs")
    if not isinstance(logs, dict) or collector not in logs:
        raise ControlProblem("precondition", f"no get_collection_log answer was given for the {collector} collector")
    log = logs[collector]
    if not isinstance(log, dict) or log.get("status") is not None or not isinstance(log.get("runs"), list):
        word = log.get("status") if isinstance(log, dict) else None
        raise ControlProblem(word if word in mc.WORST_FIRST else "error",
                             f"the collection log of the {collector} collector is not a list of runs")
    same_server(entry, log, f"the collection log of the {collector} collector")
    start, end = window
    successes, not_success = [], 0
    for row in log["runs"]:
        try:
            ran_at = mc.parse_time(row["collection_time"])
            status = str(row.get("status", "")).strip().upper()
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ControlProblem("error", f"a run of the {collector} collector has no readable collection_time") from None
        if not start <= ran_at <= end:
            continue
        # One rule for every run that is not a success: a skipped slot, a failed run, a run without permission and an
        # abandoned run each leave a stretch that the collector did not cover.
        if status == "SUCCESS":
            successes.append(ran_at)
        else:
            not_success += 1
    return sorted(successes), not_success


def longest_quiet_microseconds(times, window):
    """The longest stretch with no run, from the window start to the first run, between runs, and from the last run to the
    window end, in whole microseconds. A whole number, so that it crosses any engine's JSON as it is (#276)."""
    start, end = window
    points = [start] + times + [end]
    return max((b - a) // timedelta(microseconds=1) for a, b in zip(points, points[1:]))


def quiet_minutes(microseconds):
    """The stretch of longest_quiet_microseconds in minutes, as the control gives it: the same float whichever side of the
    summary computed it."""
    return round(timedelta(microseconds=microseconds).total_seconds() / 60, 2)


def log_summary(entry, collector, window):
    """The summary of one collector's collection log for the server of the entry and the window, from
    entry["collection_logs"] (#276). Only whole numbers and text, so a round trip through any engine's JSON cannot change it:
        problem          null, or {word, text} where collector_runs raises (the log is missing, is not a list of runs, is for
                         another server, or has a run with no readable time): `word` is the status word of the category and
                         `text` the line of its reason
        not_success      the runs in the window that are not a success
        successes        the successful runs in the window
        newest_success   the newest of them as 2026-01-15T05:59:00Z (newest_kept), or null
        longest_quiet_us the longest stretch with no successful run, in whole microseconds
    lite_to_gate computes it for each server, and build_findings reads it from there when it has no logs."""
    try:
        times, not_success = collector_runs(entry, collector, window)
    except ControlProblem as problem:
        return {"problem": {"word": problem.word, "text": problem.text}}
    return {"problem": None, "not_success": not_success, "successes": len(times), "newest_success": newest_kept(times),
            "longest_quiet_us": longest_quiet_microseconds(times, window)}


def log_controls(entry, window):
    """What lite_to_gate gives as `log_controls`: the window and the summary of every collector in the entry's collection
    logs, not only the ones that the config names, so that a collector the logs lack reads as missing whatever the config says."""
    logs = entry.get("collection_logs")
    return {"window": {"start": mc.iso_z(window[0]), "end": mc.iso_z(window[1])},
            "collectors": {name: log_summary(entry, name, window) for name in (logs if isinstance(logs, dict) else {})}}


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def usable_summary(summary):
    """True for a summary in the form of log_summary, with every field of its kind."""
    if not isinstance(summary, dict):
        return False
    problem = summary.get("problem")
    if problem is not None:
        return isinstance(problem, dict) and isinstance(problem.get("text"), str) and isinstance(problem.get("word"), str)
    return (whole(summary.get("not_success")) and whole(summary.get("successes")) and whole(summary.get("longest_quiet_us"))
            and (summary.get("newest_success") is None or isinstance(summary["newest_success"], str)))


def stored_summary(stored, collector, window):
    """The summary of one collector from the `log_controls` that lite_to_gate gave. A ControlProblem when there is none, when
    it was computed for another window, or when the collector has none (the same line as a log that was never given)."""
    missing = ControlProblem("precondition", f"no get_collection_log answer was given for the {collector} collector")
    if not isinstance(stored, dict) or not isinstance(stored.get("collectors"), dict) or collector not in stored["collectors"]:
        raise missing
    if stored.get("window") != {"start": mc.iso_z(window[0]), "end": mc.iso_z(window[1])}:
        raise ControlProblem("precondition", f"the log summary of the {collector} collector was computed for another window "
                             "than the window of the reads")
    summary = stored["collectors"][collector]
    if not usable_summary(summary):
        raise ControlProblem("error", f"the log summary of the {collector} collector is not usable")
    return summary


def summary_of(entry, collector, window):
    """The usable summary of one collector's log: computed from the entry's collection_logs, else read from its `log_controls`
    (step_records.entry_of puts it there when build_findings has no logs). A ControlProblem where the log has a problem."""
    if "collection_logs" in entry or "log_controls" not in entry:
        summary = log_summary(entry, collector, window)
    else:
        summary = stored_summary(entry["log_controls"], collector, window)
    problem = summary["problem"]
    if problem is not None:
        word = problem["word"]
        raise ControlProblem(word if word in mc.WORST_FIRST else "error", problem["text"])
    return summary


def now():
    """The clock. A function, so that a test sets the time of the run."""
    return datetime.now(timezone.utc)


def schedule_delay_minutes(config):
    """Minutes from the window end (`window_end_hour_utc`) to the time the schedule starts the run (`schedule_at_utc`), by
    the clock of the day: 60 for the shipped config. The normal nightly run reads the state this long after the window."""
    at = config.get("schedule_at_utc")
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", at) if isinstance(at, str) else None
    hour = config.get("window_end_hour_utc")
    if not m or isinstance(hour, bool) or not isinstance(hour, int):
        raise ControlProblem("precondition", "schedule_at_utc or window_end_hour_utc of the config is not usable, so the control "
                             "cannot tell a state read at the scheduled time from one read after the window")
    return (int(m.group(1)) * 60 + int(m.group(2)) - hour * 60) % 1440


def read_too_late(read_at, window, max_lag_minutes, config):
    """True when `read_at` is later than the window end plus the delay of the schedule plus the lag (#471). Lite keeps the
    newest state only, so a state read after that does not stand for the night: a rerun of a night whose setting was
    fixed since would read the fixed value. The run of the schedule is `schedule_delay_minutes` after the window end,
    and the lag is the slack of its start and its reads, so a run at its time, or late by up to the lag, passes."""
    return read_at > window[1] + timedelta(minutes=schedule_delay_minutes(config) + max_lag_minutes)


def threshold_read_at(entry, window, as_of, token=""):
    """When the blocked process threshold of get_server_config was read. A live Lite gives `captured_at` with this answer:
    the time it last connected to the server, not a time of the night (#603). An answer with none is read at `as_of`, the
    clock of the step, and a rerun the next morning reads after the window (#471). The recorded Lite of
    engines/lite-replay gives the read time of its night as `captured_at`, the name that get_query_store_health gives the
    time of its state, so a replay of a recorded night is judged at the time its state was read. It is read by
    state_read_at, as the time of the Query Store snapshot is: one that is not an ISO 8601 time is an error, and one before
    the window start does not stand for the night. One after the window end is judged by read_too_late, as the clock is: a
    read at the time of the schedule passes."""
    doc = read_doc(entry, "server_config", "get_server_config", token)
    if "captured_at" not in doc:
        return as_of
    read_at = state_read_at(doc, BAD_READ_TIME)
    if read_at < window[0]:
        # The reason names the read time, as Lite gave it and cleaned as its other text is (#603). On a live Lite this is the
        # time of its last connect, so the morning reader sees that a reconnect cures it and that the collector is not at fault.
        # captured_at is Lite's text, and a time Lite wrote can still hold the token (a token of digits), so it gets the same
        # token step as a status word (mc.status_text, #457): hidden_token first, then the escapes, then the cut. With the
        # token None it is not shown at all.
        read_text = mc.cut_whole_escapes(mc.shown(mc.hidden_token(doc["captured_at"], token)), 40)
        raise ControlProblem("not_collected", f"{EARLY_STATE} (read at {read_text})", gap=True)
    return read_at


def state_read_at(doc, problem):
    """`captured_at` of a state answer, the time Lite (or the recorded Lite of engines/lite-replay) read the state, as an
    aware UTC datetime. Both state controls read it here: the read time of the blocked process threshold and the time of
    the Query Store snapshot. The time comes from Lite, so one with no offset is UTC, as Lite writes it (mc.parse_time),
    and Lite's own form, 2026-01-15T05:30:00.0000000, reads the same in both. A ControlProblem error with `problem` when
    it is not an ISO 8601 time."""
    try:
        return mc.parse_time(doc.get("captured_at"))
    except ValueError:
        raise ControlProblem("error", problem) from None


def blocking_threshold(entry, token=""):
    doc = read_doc(entry, "server_config", "get_server_config", token)
    settings = doc.get("settings")
    rows = [s for s in settings if isinstance(s, dict) and s.get("name") == THRESHOLD_SETTING] if isinstance(settings, list) else []
    if len(rows) != 1:
        raise ControlProblem("error", f"get_server_config has no single {THRESHOLD_SETTING} setting")
    value = rows[0].get("value_in_use")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ControlProblem("error", f"{THRESHOLD_SETTING} has no whole-number value in use")
    return value


def states_match(databases):
    """True when every database is in the state it was meant to be in. Only a flag that is true or false counts."""
    matches = []
    for db in databases:
        flag = db.get("state_matches_desired") if isinstance(db, dict) else None
        if not isinstance(flag, bool):
            raise ControlProblem("error", "a database of get_query_store_health has no state_matches_desired flag")
        matches.append(flag)
    return all(matches)


def snapshot_is_fresh(captured, window, max_lag_minutes):
    """Lite keeps no history of the state, so the newest snapshot must be recent enough to stand for the window end."""
    return captured > window[1] - timedelta(minutes=max_lag_minutes)


def any_database_records(databases):
    """True when at least one database records Query Store (READ_WRITE). A database that is OFF on purpose is in its desired
    state and records nothing, so a list with no database, or only such databases, is a source that could show nothing."""
    return any(isinstance(db, dict) and str(db.get("actual_state", "")).strip().upper() == "READ_WRITE" for db in databases)


def query_store_is_on(entry, window, max_lag_minutes, config, token=""):
    """True when the newest snapshot of get_query_store_health shows every database in its desired state, at least one
    database that records, and is not older than the window end minus max_lag_minutes. A ControlProblem when the snapshot
    was taken after the window (read_too_late)."""
    doc = read_doc(entry, "query_store_health", "get_query_store_health", token)
    databases = doc.get("databases")
    if not isinstance(databases, list):
        raise ControlProblem("error", "get_query_store_health has no databases list")
    captured = state_read_at(doc, BAD_SNAPSHOT_TIME)
    if read_too_late(captured, window, max_lag_minutes, config):
        raise ControlProblem("not_collected", LATE_STATE, gap=True)
    return (states_match(databases) and any_database_records(databases)
            and snapshot_is_fresh(captured, window, max_lag_minutes))


def effective_start(raw_read):
    """The oldest time the read could see: top level for a read with rows, `hints` for an empty one."""
    try:
        doc = mc.unwrap(raw_read)
    except (ValueError, TypeError, RecursionError):
        raise ControlProblem("error", "the read is not JSON") from None
    value = doc.get("effective_start")
    if value is None and isinstance(doc.get("hints"), dict):
        value = doc["hints"].get("effective_start")
    if value is None:
        raise ControlProblem("error", "the read gave no effective_start, so how far back Lite could see is not known")
    try:
        mc.parse_time(value)
    except ValueError:
        raise ControlProblem("error", "the effective_start of the read is not a time") from None
    # Lite writes UTC without a Z in places (mc_common.parse_time reads it as UTC), and the check refuses a time with no zone.
    if not re.search(r"(Z|[+-]\d\d:\d\d)$", value.strip()):
        return value.strip() + "Z"
    return value


def reach_flags(word):
    """(reachable, can_read) from the status word of the read."""
    return word != "unavailable", word != "precondition"


def lag_of(kind, config):
    """The longest time the source may go with no record, for the category. Query Store is above 60: its health snapshot is
    taken once an hour. None when the config has no number for it, which build reports and the check refuses."""
    lags = config.get("max_lag_minutes")
    return lags.get(kind) if isinstance(lags, dict) else None


def newest_kept(times):
    return mc.iso_z(times[-1]) if times else None


def is_collecting(kind, ran, entry, window, max_lag, config, as_of, token=""):
    """The source is on and records. Every category needs a successful run of its collector in the window. Blocking also
    needs a blocked process threshold above 0, read no later than the schedule and the lag allow after the window end
    (threshold_read_at: `captured_at` of the answer, else `as_of`, the clock of the run), and Query Store a health snapshot
    that shows it on. `token` goes to each control read, for its status word (#457)."""
    if kind == "blocking":
        if ran and read_too_late(threshold_read_at(entry, window, as_of, token), window, max_lag, config):
            raise ControlProblem("not_collected", LATE_STATE, gap=True)
        return ran and blocking_threshold(entry, token) > 0
    if kind == "cpu_regression":
        return ran and query_store_is_on(entry, window, max_lag, config, token)
    return ran


def build(kind, tool, word, raw_read, window, entry, config, as_of=None, token=""):
    """(control, refusal_word, gap) for one read. A control Lite could not give has `error` set, and the check refuses it with
    refusal_word as the status word of the category. `gap` is true when the error is a gap in the collection, not a control
    that failed. `as_of` is when the run read the state (the clock when it is None). `token` is Lite's token, hidden in
    the status word of a control read that goes into `error` (#457)."""
    start, end = window
    as_of = as_of if as_of is not None else now()
    max_lag = lag_of(kind, config)
    collector = config["category_sources"][kind]
    control = {"source": tool, "window": {"start": mc.iso_z(start), "end": mc.iso_z(end)},
               "reachable": reach_flags(word)[0], "can_read": reach_flags(word)[1], "collecting": False,
               "oldest_kept": None, "newest_kept": None, "activity_in_window": 0, "longest_quiet_minutes": None,
               "error": None}
    try:
        if isinstance(max_lag, bool) or not isinstance(max_lag, (int, float)):
            raise ControlProblem("precondition", f"max_lag_minutes of the config has no number for {kind}")
        control["oldest_kept"] = effective_start(raw_read)
        summary = summary_of(entry, collector, window)
        not_success = summary["not_success"]
        if not_success:
            # A run that is not a success is a stretch in which nothing was collected. The window was not fully seen.
            raise ControlProblem("not_collected", f"{not_success} run(s) of the {collector} collector in the window did not succeed, "
                                 "so the window was not fully collected", gap=True)
        control["activity_in_window"] = summary["successes"]
        control["newest_kept"] = summary["newest_success"]
        control["longest_quiet_minutes"] = quiet_minutes(summary["longest_quiet_us"])
        control["collecting"] = is_collecting(kind, summary["successes"] > 0, entry, window, max_lag, config, as_of, token)
    except ControlProblem as problem:
        control["error"] = problem.text
        return control, problem.word, problem.gap
    return control, "error", False


def judge(kind, tool, word, rows, raw_read, window, entry, config, as_of=None, token=""):
    """The verdict of clean_result_control for a read that is data (`ok`) or empty, with its status word.

    Returns {"verdict": the check's output, "word": the status word for could_not_check, "reasons": [...]} where word and
    reasons describe why the read cannot count, and are None and [] when it can. `token` is Lite's token, which build
    hides in the status word of a control read, because the reasons reach could_not_check and the messages (#457)."""
    start, end = window
    result = {"status": "ok" if rows else "empty", "items": rows, "source": tool,
              "window": {"start": mc.iso_z(start), "end": mc.iso_z(end)}}
    control, refusal_word, gap = build(kind, tool, word, raw_read, window, entry, config, as_of, token)
    verdict = clean_result_control.check({"result": result, "control": control, "max_lag_minutes": lag_of(kind, config)})
    if verdict["continue"]:
        return {"verdict": verdict, "word": None, "reasons": []}
    # A refusal has status ok (the check did its job), which no category may carry when it could not check.
    word = refusal_word if verdict["status"] in ("ok", "empty") else verdict["status"]
    # The check words every control error as "the control failed: ...". A gap is not that: the control worked.
    reasons = [control["error"]] if gap and verdict["status"] in ("ok", "empty") else list(verdict["reasons"])
    return {"verdict": verdict, "word": word, "reasons": reasons}
