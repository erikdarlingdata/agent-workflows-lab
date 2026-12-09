"""Tests for alarm.py. Run: python components/missed-run-alarm/test_alarm.py

Two kinds of test:

1. Every case in cases/ gives the result that the case expects, with the exit
   code and the continue value that go with it. Two days of back-to-back
   hourly checks judge each scheduled time exactly once, a time whose deadline
   is in the next check's period too. Ten back-to-back hourly checks with
   stray runs raise each unmatched_run exactly once. The command line raises
   the alarm on bad input and on a crash of the check.
2. Planted defects, one at a time. Each one is a rule that went wrong in the
   field or an easy mistake in a check like this one. The test fails if a
   planted defect passes every check, because checks that pass a broken alarm
   prove nothing.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import alarm  # noqa: E402

CASES_DIR = os.path.join(HERE, "cases")
ALARM = os.path.join(HERE, "alarm.py")

# The number of cases in the folder. A wrong path or a lost file would make
# the case test run nothing and pass, so the count is pinned.
CASE_COUNT = 65


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()
CASE_INPUTS = {name: case["input"] for name, case in CASES}


def run_in_process(doc):
    """Run main() on one input document. Return (exit code, output document)."""
    stdout = io.StringIO()
    code = alarm.main(["alarm.py"], io.StringIO(json.dumps(doc)), stdout)
    return code, json.loads(stdout.getvalue())


def shape_problems(code, output):
    """The rules that hold for every output: continue, alarm, status and the exit code agree."""
    problems = []
    status = output.get("status")
    if output.get("continue") is not (status == "empty"):
        problems.append(f"continue is {output.get('continue')!r} with status {status!r}")
    if output.get("alarm") is not (status != "empty"):
        problems.append(f"alarm is {output.get('alarm')!r} with status {status!r}")
    if code != (0 if output.get("continue") is True else 1):
        problems.append(f"exit code is {code} with continue {output.get('continue')!r}")
    if status == "ok" and not output.get("alarms"):
        problems.append("status is ok with no alarm")
    if status == "empty" and output.get("alarms"):
        problems.append("status is empty with an alarm")
    return problems


def case_problems(code, output, expect):
    """One line for each way that an output differs from what its case expects."""
    problems = shape_problems(code, output)
    for field in ("status", "continue", "alarm"):
        if output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    alarms = [[a.get("code"), a.get("workflow"), a.get("scheduled_for")] for a in output.get("alarms", [])]
    if alarms != expect["alarms"]:
        problems.append(f"alarms are {alarms!r}, expected {expect['alarms']!r}")
    if "states" in expect:
        states = [[o.get("workflow"), o.get("scheduled_for"), o.get("state")] for o in output.get("occurrences", [])]
        if states != expect["states"]:
            problems.append(f"states are {states!r}, expected {expect['states']!r}")
    lists = {
        "paused": [item.get("workflow") for item in output.get("paused", [])],
        "unread_workflows": output.get("unread_workflows"),
        "unmatched_runs": [[item.get("workflow"), item.get("run_key")] for item in output.get("unmatched_runs", [])],
        "unexpected_workflows": output.get("unexpected_workflows"),
    }
    for field, found in lists.items():
        if field in expect and found != expect[field]:
            problems.append(f"{field} is {found!r}, expected {expect[field]!r}")
    messages = output.get("messages", [])
    if "messages" in expect and messages != expect["messages"]:
        problems.append(f"messages are {messages!r}, expected {expect['messages']!r}")
    if "message_count" in expect and len(messages) != expect["message_count"]:
        problems.append(f"{len(messages)} message(s), expected {expect['message_count']}: {messages!r}")
    for text in expect.get("message_contains", []):
        if not any(text in message for message in messages):
            problems.append(f"no message holds {text!r}: {messages!r}")
    return problems


def crash_problems():
    """A crash inside the check must raise the alarm: status error, continue false, exit code 1."""
    with mock.patch.object(alarm, "occurrence_state", side_effect=RuntimeError("planted crash")):
        code, output = run_in_process(CASE_INPUTS["healthy-three-days.json"])
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("continue") is not False or output.get("alarm") is not True:
        problems.append(f"continue is {output.get('continue')!r} and alarm {output.get('alarm')!r}")
    return problems


# Two days of hourly checks, each from the previous check's as_of. The
# hourly-load deadlines fall on the hour, on the edge between two periods. The
# morning-check time is 12:45Z and its deadline 13:15Z, so the check that holds
# the time is not the check that holds the deadline.
BACK_TO_BACK_SCHEDULES = [
    {"workflow": "hourly-load", "daily_at": ["07:00", "08:00"], "utc_offset": "Z", "due_within_seconds": 3600, "enabled": True},
    {"workflow": "morning-check", "daily_at": ["07:45"], "utc_offset": "-05:00", "due_within_seconds": 1800, "enabled": True},
]
BACK_TO_BACK_TIMES = sorted(
    [
        ["hourly-load", "2026-01-14T07:00:00Z"],
        ["hourly-load", "2026-01-14T08:00:00Z"],
        ["morning-check", "2026-01-14T12:45:00Z"],
        ["hourly-load", "2026-01-15T07:00:00Z"],
        ["hourly-load", "2026-01-15T08:00:00Z"],
        ["morning-check", "2026-01-15T12:45:00Z"],
    ]
)


def back_to_back_problems():
    """Back-to-back checks judge each scheduled time exactly once, and no time falls between two checks."""
    start = datetime(2026, 1, 14, tzinfo=timezone.utc)
    judged = []
    problems = []
    for hour in range(48):
        check_from = start + timedelta(hours=hour)
        doc = {
            "check_from": alarm.utc_text(check_from),
            "as_of": alarm.utc_text(check_from + timedelta(hours=1)),
            "schedules": BACK_TO_BACK_SCHEDULES,
            "runs": [],
        }
        code, output = run_in_process(doc)
        problems.extend(f"check {doc['check_from']}: {problem}" for problem in shape_problems(code, output))
        judged.extend([o.get("workflow"), o.get("scheduled_for")] for o in output.get("occurrences", []))
    if sorted(judged) != BACK_TO_BACK_TIMES:
        problems.append(f"judged {sorted(judged)!r}, expected each of {BACK_TO_BACK_TIMES!r} once")
    return problems


# Hourly checks from 06:00Z to 16:00Z, each from the previous check's as_of,
# with stray runs. Each check reads its runs as "Use" says: the runs that
# started by its as_of and whose scheduled_for or started_at is in the read
# window. A finish after as_of is not known yet, so the run is still running.
# 09:30Z starts after its deadline, 11:40Z has a start in two periods, and
# 12:30Z starts at an as_of exactly. Each must raise unmatched_run once.
def stray_at(hour, minute=0, second=0):
    return datetime(2026, 1, 14, hour, minute, second, tzinfo=timezone.utc)


STRAY_SCHEDULES = [
    {"workflow": "morning-check", "daily_at": ["07:00"], "utc_offset": "Z", "due_within_seconds": 1800, "enabled": True},
]
STRAY_RUNS = [
    # run_key, scheduled_for, started_at, finished_at, status once finished
    ("run-14", stray_at(7), stray_at(7, 0, 5), stray_at(7, 10), "succeeded"),
    ("run-20", stray_at(9, 30), stray_at(10, 10), stray_at(10, 20), "succeeded"),
    ("run-21", stray_at(11, 40), stray_at(11, 45), stray_at(11, 50), "failed"),
    ("run-22", stray_at(11, 40), stray_at(12, 10), stray_at(12, 20), "succeeded"),
    ("run-23", stray_at(12, 30), stray_at(13), stray_at(13, 10), "succeeded"),
]
STRAY_ALARMS = [
    ["unmatched_run", "morning-check", "2026-01-14T09:30:00Z"],
    ["unmatched_run", "morning-check", "2026-01-14T11:40:00Z"],
    ["unmatched_run", "morning-check", "2026-01-14T12:30:00Z"],
]
STRAY_STATES = [["morning-check", "2026-01-14T07:00:00Z", "ok"]]


def stray_runs_read(check_from, as_of):
    """The runs that one check reads. The window is check_from minus the deadline to as_of plus one hour, end left out."""
    window_start = check_from - timedelta(seconds=1800)
    window_end = as_of + timedelta(hours=1)
    runs = []
    for run_key, scheduled, started, finished, status in STRAY_RUNS:
        if started > as_of or not any(window_start <= moment < window_end for moment in (scheduled, started)):
            continue
        done = finished <= as_of
        runs.append(
            {
                "workflow": "morning-check",
                "run_key": run_key,
                "scheduled_for": alarm.utc_text(scheduled),
                "started_at": alarm.utc_text(started),
                "finished_at": alarm.utc_text(finished) if done else None,
                "status": status if done else "running",
                "attempts": 1,
                "open_step": None if done else "send-report",
            }
        )
    return runs


def stray_runs_problems():
    """Back-to-back checks with stray runs raise each unmatched_run once and judge the 07:00Z time once."""
    alarms = []
    states = []
    problems = []
    for hour in range(10):
        check_from = stray_at(6) + timedelta(hours=hour)
        as_of = check_from + timedelta(hours=1)
        doc = {
            "check_from": alarm.utc_text(check_from),
            "as_of": alarm.utc_text(as_of),
            "schedules": STRAY_SCHEDULES,
            "runs": stray_runs_read(check_from, as_of),
            "read_error": None,
        }
        code, output = run_in_process(doc)
        where = f"check {doc['check_from']}"
        problems.extend(f"{where}: {problem}" for problem in shape_problems(code, output))
        if output.get("status") not in ("ok", "empty"):
            problems.append(f"{where}: status is {output.get('status')!r}: {output.get('messages')!r}")
        alarms.extend([a.get("code"), a.get("workflow"), a.get("scheduled_for")] for a in output.get("alarms", []))
        states.extend([o.get("workflow"), o.get("scheduled_for"), o.get("state")] for o in output.get("occurrences", []))
    if sorted(alarms) != STRAY_ALARMS:
        problems.append(f"alarms are {sorted(alarms)!r}, expected each of {STRAY_ALARMS!r} once")
    if states != STRAY_STATES:
        problems.append(f"states are {states!r}, expected {STRAY_STATES!r}")
    return problems


def all_problems():
    """Run every case, both sets of back-to-back checks and the crash rule in this process. Return (check, problem) pairs."""
    found = []
    for name, case in CASES:
        code, output = run_in_process(case["input"])
        found.extend((name, problem) for problem in case_problems(code, output, case["expect"]))
    found.extend(("back-to-back checks", problem) for problem in back_to_back_problems())
    found.extend(("back-to-back checks with stray runs", problem) for problem in stray_runs_problems())
    found.extend(("a crash inside the check", problem) for problem in crash_problems())
    return found


# Planted defects. Each replaces one rule in alarm.py.

REAL_PARSE_TIME = alarm.parse_time
REAL_OCCURRENCES_BETWEEN = alarm.occurrences_between
REAL_OCCURRENCES_TO_CHECK = alarm.occurrences_to_check
REAL_OCCURRENCE_STATE = alarm.occurrence_state
REAL_READ_ERROR_MESSAGE = alarm.read_error_message
REAL_UNMATCHED_TEXT = alarm.unmatched_text
REAL_CHECK_RUN_TIMES = alarm.check_run_times
REAL_RUN_BELONGS = alarm.run_belongs
REAL_ALARM_MESSAGE = alarm.alarm_message
REAL_CHECK_RUN_STATUS = alarm.check_run_status
REAL_READ_PERIOD = alarm.read_period
REAL_OCCURRENCES_TO_CHECK = alarm.occurrences_to_check
REAL_UNMATCHED_JUDGED = alarm.unmatched_judged
REAL_CHECK_JUDGE_UNTIL = alarm.check_judge_until
LATE = timedelta(seconds=5)


def period_that_judges_to_as_of(doc, problems):
    """judge_until is ignored, so every time up to as_of is judged (#497)."""
    period = REAL_READ_PERIOD(doc, problems)
    return None if period is None else (period[0], period[1], period[1])


def judge_until_not_checked(check_from, as_of, judge_until):
    return []


def judge_until_at_as_of_refused(check_from, as_of, judge_until):
    if judge_until == as_of:
        return [f"judge_until {alarm.utc_text(judge_until)} is after as_of {alarm.utc_text(as_of)}"]
    return REAL_CHECK_JUDGE_UNTIL(check_from, as_of, judge_until)


def judge_until_that_is_not_a_time_ignored(doc, problems):
    if "judge_until" in doc:
        try:
            REAL_PARSE_TIME(doc["judge_until"], "judge_until")
        except alarm.InputProblem:
            doc = {name: value for name, value in doc.items() if name != "judge_until"}
    return REAL_READ_PERIOD(doc, problems)


def deadlines_judged_late(schedule, check_from, limit):
    return REAL_OCCURRENCES_TO_CHECK(schedule, check_from, limit + LATE)


def unmatched_judged_late(schedule, scheduled, group, check_from, limit):
    return REAL_UNMATCHED_JUDGED(schedule, scheduled, group, check_from, limit + LATE)


def naive_read_as_utc(value, where):
    try:
        return REAL_PARSE_TIME(value, where)
    except alarm.InputProblem:
        return REAL_PARSE_TIME(value + "Z", where)


def newest_only(schedule, check_from, as_of):
    return REAL_OCCURRENCES_TO_CHECK(schedule, check_from, as_of)[-1:]


def times_in_period(schedule, check_from, as_of):
    return REAL_OCCURRENCES_BETWEEN(schedule, check_from, as_of)


def pending_never_judged_again(schedule, check_from, as_of):
    due = timedelta(seconds=schedule["due_within_seconds"])
    return [moment for moment in REAL_OCCURRENCES_BETWEEN(schedule, check_from, as_of) if moment + due <= as_of]


def nearest_time(started, previous, scheduled, following):
    return previous + (scheduled - previous) / 2 <= started < scheduled + (following - scheduled) / 2


def by_start_only(run, previous, scheduled, following):
    return REAL_RUN_BELONGS(run["started_at"], previous, scheduled, following)


def success_hides_unfinished(runs, due):
    if any(alarm.succeeded(run) for run in runs):
        return REAL_OCCURRENCE_STATE([run for run in runs if alarm.is_finished(run)], due)
    return REAL_OCCURRENCE_STATE(runs, due)


def failed_hides_unfinished(runs, due):
    finished = [run for run in runs if alarm.is_finished(run)]
    if finished and not any(alarm.succeeded(run) for run in runs):
        return "failed"
    return REAL_OCCURRENCE_STATE(runs, due)


def incomplete_counts_as_success(run):
    return alarm.is_finished(run) and run["status"] in ("succeeded", "incomplete")


def incomplete_reads_as_failed(runs, due):
    state = REAL_OCCURRENCE_STATE(runs, due)
    return "failed" if state == "incomplete" else state


def failed_hides_incomplete(runs, due):
    state = REAL_OCCURRENCE_STATE(runs, due)
    if state == "incomplete" and any(run["status"] == "failed" for run in runs):
        return "failed"
    return state


def incomplete_hides_success(runs, due):
    if any(alarm.ended_incomplete(run) for run in runs) and all(alarm.is_finished(run) for run in runs):
        return "incomplete"
    return REAL_OCCURRENCE_STATE(runs, due)


def incomplete_message_says_failed(state, workflow, scheduled, due, runs):
    return REAL_ALARM_MESSAGE("failed" if state == "incomplete" else state, workflow, scheduled, due, runs)


def incomplete_message_names_the_earliest_run(state, workflow, scheduled, due, runs):
    if state == "incomplete":
        first = min((run for run in runs if alarm.ended_incomplete(run)), key=lambda run: run["finished_at"])
        return (
            f"{workflow}: the run for {alarm.utc_text(scheduled)} finished at {alarm.utc_text(first['finished_at'])} "
            f"({first['run_key']}), but it ended incomplete: its list of findings or its finding history has a gap, and the report says which"
        )
    return REAL_ALARM_MESSAGE(state, workflow, scheduled, due, runs)


def incomplete_message_names_the_last_run_in_the_input(state, workflow, scheduled, due, runs):
    if state == "incomplete":
        last = max((run for run in runs if alarm.ended_incomplete(run)), key=lambda run: run["index"])
        return (
            f"{workflow}: the run for {alarm.utc_text(scheduled)} finished at {alarm.utc_text(last['finished_at'])} "
            f"({last['run_key']}), but it ended incomplete: its list of findings or its finding history has a gap, and the report says which"
        )
    return REAL_ALARM_MESSAGE(state, workflow, scheduled, due, runs)


def incomplete_message_names_the_run_that_started_last(state, workflow, scheduled, due, runs):
    if state == "incomplete":
        last = max((run for run in runs if alarm.ended_incomplete(run)), key=lambda run: run["started_at"])
        return (
            f"{workflow}: the run for {alarm.utc_text(scheduled)} finished at {alarm.utc_text(last['finished_at'])} "
            f"({last['run_key']}), but it ended incomplete: its list of findings or its finding history has a gap, and the report says which"
        )
    return REAL_ALARM_MESSAGE(state, workflow, scheduled, due, runs)


def incomplete_message_names_the_run_that_finished_last_of_any_status(state, workflow, scheduled, due, runs):
    if state == "incomplete":
        last = max((run for run in runs if alarm.is_finished(run)), key=lambda run: run["finished_at"])
        return (
            f"{workflow}: the run for {alarm.utc_text(scheduled)} finished at {alarm.utc_text(last['finished_at'])} "
            f"({last['run_key']}), but it ended incomplete: its list of findings or its finding history has a gap, and the report says which"
        )
    return REAL_ALARM_MESSAGE(state, workflow, scheduled, due, runs)


def incomplete_status_refused(status, has_finish, where):
    if status == "incomplete":
        return [f"{where}.status is not valid: {status!r}"]
    return REAL_CHECK_RUN_STATUS(status, has_finish, where)


def start_not_checked(started, finished, as_of, where):
    return [problem for problem in REAL_CHECK_RUN_TIMES(started, finished, as_of, where) if ".started_at " not in problem]


def fail_quiet(status, messages):
    return {
        "status": "empty",
        "continue": True,
        "alarm": False,
        "occurrences": [],
        "alarms": [],
        "paused": [],
        "unread_workflows": [],
        "unmatched_runs": [],
        "unexpected_workflows": [],
        "messages": messages,
    }


# An unmatched time judged by its deadline, as a scheduled time is. A run that
# starts after the check whose period holds its deadline is not in that
# check's input, and every later check has a check_from at or after the
# deadline, so no check raises unmatched_run. The case of such a run alone
# must catch it.
JUDGED_BY_DEADLINE_CASE = "unmatched-run-starts-after-its-deadline.json"
UNMATCHED_JUDGED_BY_DEADLINE = (
    "an unmatched time is judged by its deadline, so a run that starts after the deadline raises no alarm",
    "unmatched_judged",
    lambda schedule, scheduled, group, check_from, as_of: alarm.is_judged(
        scheduled + timedelta(seconds=schedule["due_within_seconds"]), check_from, as_of
    ),
)

# The edges of the first-start rule. No case holds them, so the back-to-back
# checks with stray runs alone must catch each one: 12:30Z starts at an as_of,
# so it is the next check_from too, and 11:40Z has a first start, a later
# start and a deadline in three different checks.
def first_start(group):
    return min(run["started_at"] for run in group)


FIRST_START_EDGES = [
    (
        "an unmatched time whose first start is check_from is judged again",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: check_from <= first_start(group) <= as_of,
    ),
    (
        "an unmatched time whose first start is as_of is left for the next check",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: check_from < first_start(group) < as_of,
    ),
    (
        "an unmatched time is judged by the last start of its runs",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: alarm.is_judged(
            max(run["started_at"] for run in group), check_from, as_of
        ),
    ),
    (
        "an unmatched time is judged by its deadline or by its first start",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: alarm.is_judged(
            scheduled + timedelta(seconds=schedule["due_within_seconds"]), check_from, as_of
        )
        or alarm.is_judged(first_start(group), check_from, as_of),
    ),
]

# A time is checked when the time itself is in the period, and only once its
# deadline has passed. A time whose deadline falls in the next period is then
# judged by neither check. The back-to-back checks alone must catch it.
PENDING_NEVER_JUDGED_AGAIN = (
    "a time still pending at one check is never judged again",
    "occurrences_to_check",
    pending_never_judged_again,
)

DEFECTS = [
    ("a run on any day counts for every scheduled time", "run_belongs", lambda started, previous, scheduled, following: True),
    ("a run matched by its start counts for the nearest scheduled time", "run_belongs", nearest_time),
    ("scheduled_for is ignored, so every run counts by its start", "counts_for", by_start_only),
    ("a manual run counts toward ran_twice", "is_manual", lambda run: False),
    ("a run that has not finished counts as finished", "is_finished", lambda run: True),
    (
        "a run whose status is succeeded or failed counts as finished",
        "is_finished",
        lambda run: run["finished_at"] is not None or run["status"] != "running",
    ),
    ("a finished run with status running passes", "check_run_status", lambda status, has_finish, where: []),
    ("a failed run counts as a success", "succeeded", lambda run: True),
    ("an incomplete run counts as a success", "succeeded", incomplete_counts_as_success),
    ("an incomplete run reads as failed", "occurrence_state", incomplete_reads_as_failed),
    ("a failed attempt beside an incomplete run gives failed", "occurrence_state", failed_hides_incomplete),
    ("an incomplete run hides a run that succeeded for the same time", "occurrence_state", incomplete_hides_success),
    ("the alarm for an incomplete run says failed", "alarm_message", incomplete_message_says_failed),
    ("the message of an incomplete time names the earliest incomplete run and not the latest", "alarm_message",
     incomplete_message_names_the_earliest_run),
    ("the message of an incomplete time names the incomplete run that is last in the input and not the one that finished last",
     "alarm_message", incomplete_message_names_the_last_run_in_the_input),
    ("the message of an incomplete time names the incomplete run that started last and not the one that finished last",
     "alarm_message", incomplete_message_names_the_run_that_started_last),
    ("the message of an incomplete time names the run that finished last of any status, a failed attempt included, and not the incomplete run",
     "alarm_message", incomplete_message_names_the_run_that_finished_last_of_any_status),
    ("a finished run with status incomplete is refused", "check_run_status", incomplete_status_refused),
    ("a run that finished late counts as on time", "on_time", lambda run, due: True),
    ("a finish exactly at the deadline counts as late", "on_time", lambda run, due: run["finished_at"] < due),
    ("a second successful run raises no alarm", "more_than_one_success", lambda successes: False),
    ("a success hides a run that has not finished", "occurrence_state", success_hides_unfinished),
    ("a failed attempt beside a run that has not finished gives failed", "occurrence_state", failed_hides_unfinished),
    ("only the newest scheduled time is checked", "occurrences_to_check", newest_only),
    ("a time is checked only when the time itself is in the period", "occurrences_to_check", times_in_period),
    PENDING_NEVER_JUDGED_AGAIN,
    ("a time is judged before its deadline", "is_judged", lambda due, check_from, as_of: check_from < due),
    ("a time whose deadline is check_from is judged again", "is_judged", lambda due, check_from, as_of: check_from <= due <= as_of),
    ("a time whose deadline is as_of is left for the next check", "is_judged", lambda due, check_from, as_of: check_from < due < as_of),
    ("a switched-off schedule is skipped with no alarm", "disabled_alarm", lambda schedule, as_of: None),
    ("a switched-off schedule hides the runs of its times", "reported", lambda expected, counted: expected),
    ("judge_until is ignored, so every time up to as_of is judged", "read_period", period_that_judges_to_as_of),
    ("a judge_until that is not a valid period is accepted", "check_judge_until", judge_until_not_checked),
    ("a judge_until equal to as_of is refused", "check_judge_until", judge_until_at_as_of_refused),
    ("a judge_until that is not a time is ignored", "read_period", judge_until_that_is_not_a_time_ignored),
    ("a deadline after judge_until is judged by this check", "occurrences_to_check", deadlines_judged_late),
    ("an unmatched run that started after judge_until is judged by this check", "unmatched_judged", unmatched_judged_late),
    ("a pause is ignored", "pause_in_force", lambda schedule, moment: False),
    ("a pause never ends", "pause_in_force", lambda schedule, moment: schedule["paused_until"] is not None),
    ("active_from is ignored", "active_at", lambda schedule, moment: True),
    ("weekdays are ignored", "runs_on", lambda schedule, day: True),
    ("a read error is ignored", "read_error_message", lambda doc: None),
    (
        "a read error is ignored when runs is not empty",
        "read_error_message",
        lambda doc: None if doc.get("runs") else REAL_READ_ERROR_MESSAGE(doc),
    ),
    (
        "a blank read error counts as no error",
        "read_error_message",
        lambda doc: REAL_READ_ERROR_MESSAGE(doc) if doc.get("read_error") else None,
    ),
    ("a read error for one workflow is ignored", "workflow_read_errors", lambda doc, workflows, problems: {}),
    ("the same run listed twice passes", "check_duplicate_runs", lambda runs: []),
    ("a time with no UTC offset reads as UTC", "parse_time", naive_read_as_utc),
    ("a deadline longer than the gap to the next run passes", "check_deadline", lambda schedule: []),
    (
        "a run record from after as_of, or one that ends before it starts, passes",
        "check_run_times",
        lambda started, finished, as_of, where: [],
    ),
    ("a run that starts after as_of passes", "check_run_times", start_not_checked),
    ("runs for a workflow with no schedule are not listed", "unexpected_workflows", lambda schedules, runs: []),
    ("a run scheduled for a time its schedule does not have is not listed", "unmatched_runs", lambda schedule, runs: []),
    (
        "a run scheduled for a time its schedule does not have raises no alarm",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: False,
    ),
    (
        "a run scheduled for a time its schedule does not have raises its alarm at every check",
        "unmatched_judged",
        lambda schedule, scheduled, group, check_from, as_of: True,
    ),
    UNMATCHED_JUDGED_BY_DEADLINE,
    *FIRST_START_EDGES,
    (
        "two runs for one unmatched time raise an alarm each",
        "unmatched_groups",
        lambda schedule, runs: [(run["scheduled"], [run]) for run in alarm.unmatched_runs(schedule, runs)],
    ),
    (
        "the unmatched_run message leaves out the workflow",
        "unmatched_text",
        lambda schedule, scheduled, group: REAL_UNMATCHED_TEXT(schedule, scheduled, group).split(": ", 1)[1],
    ),
    ("continue follows the status word, so a check that found an alarm continues", "continue_for", lambda status: status in ("ok", "empty")),
    ("a check that cannot answer stays quiet", "failure_document", fail_quiet),
]


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertEqual(len(CASES), CASE_COUNT, [name for name, _ in CASES])

    def test_every_case_gives_its_expected_result(self):
        for name, case in CASES:
            with self.subTest(case=name):
                code, output = run_in_process(case["input"])
                self.assertEqual(case_problems(code, output, case["expect"]), [])

    def test_back_to_back_checks_judge_each_time_once(self):
        self.assertEqual(back_to_back_problems(), [])

    def test_back_to_back_checks_with_stray_runs_raise_each_unmatched_run_once(self):
        self.assertEqual(stray_runs_problems(), [])

    def test_a_crash_inside_the_check_raises_the_alarm(self):
        self.assertEqual(crash_problems(), [])


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 63)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(alarm, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")

    def test_the_back_to_back_checks_alone_catch_a_time_that_is_never_judged_again(self):
        description, target, replacement = PENDING_NEVER_JUDGED_AGAIN
        with mock.patch.object(alarm, target, replacement):
            found = back_to_back_problems()
        self.assertTrue(found, f"the planted defect '{description}' passed the back-to-back checks")

    def test_the_back_to_back_checks_with_stray_runs_alone_catch_each_edge_of_the_first_start_rule(self):
        for description, target, replacement in FIRST_START_EDGES:
            with self.subTest(defect=description):
                with mock.patch.object(alarm, target, replacement):
                    found = stray_runs_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed the back-to-back checks with stray runs")

    def test_the_case_of_a_run_that_starts_after_its_deadline_catches_judging_by_the_deadline(self):
        description, target, replacement = UNMATCHED_JUDGED_BY_DEADLINE
        case = dict(CASES)[JUDGED_BY_DEADLINE_CASE]
        with mock.patch.object(alarm, target, replacement):
            code, output = run_in_process(case["input"])
        found = case_problems(code, output, case["expect"])
        self.assertTrue(found, f"the planted defect '{description}' passed {JUDGED_BY_DEADLINE_CASE}")


class CommandLineTests(unittest.TestCase):
    def run_alarm(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, "-I", "-B", ALARM, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def test_three_good_mornings_exit_0(self):
        code, output = self.run_alarm(stdin=json.dumps(CASE_INPUTS["healthy-three-days.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["status"]), (0, True, "empty"))

    def test_a_missed_run_exits_1(self):
        code, output = self.run_alarm(stdin=json.dumps(CASE_INPUTS["missed-today.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "ok"))

    def test_text_that_is_not_json_raises_the_alarm_with_json_output(self):
        code, output = self.run_alarm(stdin=b"this is not json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_missing_input_file_raises_the_alarm(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_alarm(os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_two_arguments_raise_the_alarm(self):
        code, output = self.run_alarm("one.json", "two.json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "runs.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(CASE_INPUTS["healthy-three-days.json"], indent=2))
            code, output = self.run_alarm(path)
        self.assertEqual((code, output["status"]), (0, "empty"))


if __name__ == "__main__":
    unittest.main()
