"""missed-run-alarm: raise an alarm for each scheduled run that did not start,
did not finish, failed, finished late or ran twice, and for each run at a time
that its schedule does not have.

usage: python alarm.py [input.json]

With no file named, the check reads its input from standard input. It writes
one JSON document to standard output. The exit code is 0 when that document
says "continue": true, and 1 otherwise. README.md holds the contract.

Each rule is a small function, so that the test can plant a defect in one rule
and prove that the cases catch it.
"""
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone

# The most problem lines that one output carries. The rest are counted.
MAX_MESSAGES = 50

# The values of status in a run record, as the run ledger writes them. They
# are the state of the run, not status words of this check.
RUN_STATUSES = ("running", "succeeded", "failed", "incomplete")
FINISHED_STATUSES = ("succeeded", "failed", "incomplete")

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

TIME_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)
CLOCK_PATTERN = re.compile(r"^(\d{2}):(\d{2})$")
OFFSET_PATTERN = re.compile(r"^([+-])(\d{2}):(\d{2})$")

DAY = timedelta(days=1)
# Wider than the longest gap between two times of a schedule that runs on one weekday only.
SEARCH = timedelta(days=8)
TICK = timedelta(microseconds=1)


class InputProblem(Exception):
    """One value in the input is not valid."""


def shown(value):
    """A short form of an input value for a message."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def parse_time(value, where):
    """Read an ISO 8601 time that carries a UTC offset.

    A time with no offset reads as UTC on one computer and as local time on
    another, which moves a run to another scheduled time, so it is a problem.
    """
    if not isinstance(value, str):
        raise InputProblem(f"{where} is not a time string: {shown(value)}")
    match = TIME_PATTERN.match(value.strip())
    if not match:
        raise InputProblem(f"{where} is not an ISO 8601 time: {shown(value)}")
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if offset is None:
        raise InputProblem(f"{where} has no UTC offset: {shown(value)}")
    try:
        if offset == "Z":
            zone = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0")[:6].ljust(6, "0")), zone,
        )
    except ValueError as error:
        raise InputProblem(f"{where} is not a valid time: {shown(value)} ({error})")


def parse_offset(value, where):
    """Read a fixed UTC offset such as -05:00, +01:00 or Z."""
    if value == "Z":
        return timezone.utc
    match = OFFSET_PATTERN.match(value) if isinstance(value, str) else None
    if not match or int(match.group(2)) > 23 or int(match.group(3)) > 59:
        raise InputProblem(f"{where} is not a UTC offset such as -05:00 or Z: {shown(value)}")
    sign = 1 if match.group(1) == "+" else -1
    return timezone(sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3))))


def parse_clock(value, where):
    """Read a time of day as (hour, minute), such as 07:00."""
    match = CLOCK_PATTERN.match(value) if isinstance(value, str) else None
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise InputProblem(f"{where} is not a time of day such as 07:00: {shown(value)}")
    return int(match.group(1)), int(match.group(2))


def parse_weekdays(value, where):
    """Read a list of days such as ["mon", "fri"] as weekday numbers, Monday 0. None means every day."""
    if value is None:
        return None
    names = [name.lower() if isinstance(name, str) else name for name in value] if isinstance(value, list) else []
    if not names or any(name not in WEEKDAYS for name in names) or len(set(names)) != len(names):
        raise InputProblem(
            f"{where} is not a list of different days from mon, tue, wed, thu, fri, sat and sun: {shown(value)}"
        )
    return frozenset(WEEKDAYS.index(name) for name in names)


def utc_text(moment):
    """A time as ISO 8601 in UTC, with a Z, and milliseconds only when the time has them."""
    moment = moment.astimezone(timezone.utc)
    if moment.microsecond == 0:
        spec = "seconds"
    elif moment.microsecond % 1000 == 0:
        spec = "milliseconds"
    else:
        spec = "microseconds"
    return moment.isoformat(timespec=spec).replace("+00:00", "Z")


def seconds_between(earlier, later):
    """Whole seconds when the difference is whole, else three decimals."""
    seconds = (later - earlier).total_seconds()
    return int(seconds) if seconds == int(seconds) else round(seconds, 3)


def error_text(value, what):
    """The text of a reader's error. Any value other than null is an error, a blank one too."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return f"the reader set {what} to {shown(value)}"


def read_error_message(doc):
    """The reader's error for the whole read, or None when the run records were read.

    Any value other than null or a missing field counts as an error, so a
    reader that signals a failure in an odd way still stops the check.
    """
    value = doc.get("read_error")
    if value is None:
        return None
    return error_text(value, "read_error")


def workflow_read_errors(doc, workflows, problems):
    """The workflows whose run records could not be read, each with its error.

    A null value means that the read of the workflow worked. Any other value is
    the error.
    """
    value = doc.get("workflow_read_errors")
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"workflow_read_errors is not an object: {shown(value)}")
        return {}
    errors = {}
    for workflow, error in value.items():
        if workflow not in workflows:
            problems.append(f"workflow_read_errors names {shown(workflow)}, which has no schedule")
        elif error is not None:
            errors[workflow] = error_text(error, f"workflow_read_errors[{shown(workflow)}]")
    return errors


def check_period(check_from, as_of):
    """The rules for the period. Returns one line for each problem."""
    if check_from >= as_of:
        return [f"check_from {utc_text(check_from)} is not before as_of {utc_text(as_of)}"]
    return []


def check_judge_until(check_from, as_of, judge_until):
    """judge_until is the end of the times that are judged. It lies after check_from and not after as_of (#497)."""
    if judge_until <= check_from:
        return [f"judge_until {utc_text(judge_until)} is not after check_from {utc_text(check_from)}"]
    if judge_until > as_of:
        return [f"judge_until {utc_text(judge_until)} is after as_of {utc_text(as_of)}"]
    return []


def read_period(doc, problems):
    """Return (check_from, as_of, judge_until), or None when a time is not valid.

    judge_until is optional and is as_of when it is missing. A run that finishes after the read began is not in the
    records, so a check that reads the ledger sends the time before its first read: a deadline after it is left for the
    next check, which reads the run. A deadline between that time and as_of would otherwise read as a run that did not finish.
    """
    times = []
    for field in ("check_from", "as_of"):
        if field not in doc:
            problems.append(f"{field} is missing")
            continue
        try:
            times.append(parse_time(doc[field], field))
        except InputProblem as problem:
            problems.append(str(problem))
    if len(times) != 2:
        return None
    problems.extend(check_period(*times))
    judge_until = times[1]
    if "judge_until" in doc:
        try:
            judge_until = parse_time(doc["judge_until"], "judge_until")
        except InputProblem as problem:
            problems.append(str(problem))
        else:
            if not check_period(*times):
                problems.extend(check_judge_until(times[0], times[1], judge_until))
    return times[0], times[1], judge_until


def shortest_gap(clocks):
    """The shortest time in seconds from one scheduled time of day to the next, across midnight too."""
    minutes = sorted(hour * 60 + minute for hour, minute in clocks)
    gaps = [later - earlier for earlier, later in zip(minutes, minutes[1:])]
    gaps.append(minutes[0] + 24 * 60 - minutes[-1])
    return min(gaps) * 60


def check_deadline(schedule):
    """A deadline longer than the gap to the next scheduled time lets one run count for two."""
    gap = shortest_gap(schedule["clocks"])
    if schedule["due_within_seconds"] > gap:
        return [
            f"{schedule['workflow']}: due_within_seconds {schedule['due_within_seconds']} is longer "
            f"than the shortest gap between its scheduled times ({gap} s)"
        ]
    return []


def read_optional_time(item, field, where, problems):
    """Return (time or None, valid). A missing or null field is None and valid."""
    value = item.get(field)
    if value is None:
        return None, True
    try:
        return parse_time(value, f"{where}.{field}"), True
    except InputProblem as problem:
        problems.append(str(problem))
        return None, False


def read_schedules(doc, problems):
    """Return the schedules as a list of dicts, one for each workflow."""
    value = doc.get("schedules")
    if not isinstance(value, list) or not value:
        problems.append("schedules is missing, empty or not a list, so there is nothing to check")
        return []
    schedules = []
    names = set()
    for index, item in enumerate(value):
        where = f"schedules[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        good = True
        workflow = item.get("workflow")
        if not isinstance(workflow, str) or not workflow.strip():
            problems.append(f"{where}.workflow is missing or empty")
            good = False
        elif workflow in names:
            problems.append(f"{where}.workflow {shown(workflow)} is listed twice. List all its times in one daily_at")
            good = False
        clocks = []
        daily_at = item.get("daily_at")
        if not isinstance(daily_at, list) or not daily_at:
            problems.append(f"{where}.daily_at is missing, empty or not a list")
            good = False
        else:
            for position, text in enumerate(daily_at):
                try:
                    clocks.append(parse_clock(text, f"{where}.daily_at[{position}]"))
                except InputProblem as problem:
                    problems.append(str(problem))
                    good = False
            if len(set(clocks)) != len(clocks):
                problems.append(f"{where}.daily_at lists a time twice")
                good = False
        zone = weekdays = None
        try:
            zone = parse_offset(item.get("utc_offset"), f"{where}.utc_offset")
        except InputProblem as problem:
            problems.append(str(problem))
            good = False
        try:
            weekdays = parse_weekdays(item.get("weekdays"), f"{where}.weekdays")
        except InputProblem as problem:
            problems.append(str(problem))
            good = False
        limit = item.get("due_within_seconds")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or not math.isfinite(limit)
            or limit <= 0
        ):
            problems.append(f"{where}.due_within_seconds is not a positive number: {shown(limit)}")
            good = False
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            problems.append(f"{where}.enabled is not true or false: {shown(enabled)}")
            good = False
        active_from, valid = read_optional_time(item, "active_from", where, problems)
        good = good and valid
        paused_until, valid = read_optional_time(item, "paused_until", where, problems)
        good = good and valid
        reason = item.get("pause_reason")
        if reason is not None and not isinstance(reason, str):
            problems.append(f"{where}.pause_reason is not text: {shown(reason)}")
            good = False
        if good:
            names.add(workflow)
            schedule = {
                "workflow": workflow,
                "clocks": sorted(clocks),
                "zone": zone,
                "utc_offset": item["utc_offset"],
                "weekdays": weekdays,
                "due_within_seconds": limit,
                "enabled": enabled,
                "active_from": active_from,
                "paused_until": paused_until,
                "pause_reason": reason,
            }
            problems.extend(check_deadline(schedule))
            schedules.append(schedule)
    return schedules


def check_run_times(started, finished, as_of, where):
    """A run record from after as_of, or one that ends before it starts, means a wrong clock or a wrong as_of."""
    problems = []
    if finished is not None and finished < started:
        problems.append(f"{where}.finished_at {utc_text(finished)} is before its started_at {utc_text(started)}")
    if as_of is not None:
        for field, moment in (("started_at", started), ("finished_at", finished)):
            if moment is not None and moment > as_of:
                problems.append(
                    f"{where}.{field} {utc_text(moment)} is after as_of {utc_text(as_of)}. "
                    f"The clocks disagree or as_of is wrong"
                )
    return problems


def check_run_status(status, has_finish, where):
    """status is the state of the run. A record with a finish time ended as succeeded, failed or incomplete."""
    if status not in RUN_STATUSES:
        return [f"{where}.status is not running, succeeded, failed or incomplete: {shown(status)}"]
    if has_finish and status not in FINISHED_STATUSES:
        return [f"{where} has a finished_at with status {shown(status)}. A finished run is succeeded, failed or incomplete"]
    return []


def check_duplicate_runs(runs):
    """A run listed twice, from a join or from two overlapping reads, is a broken read, not a second run."""
    first = {}
    problems = []
    for run in runs:
        key = (run["workflow"], str(run["run_key"]))
        if key in first:
            problems.append(
                f"runs[{first[key]}] and runs[{run['index']}] are both {run['workflow']} {shown(run['run_key'])}. "
                f"Each run is listed once"
            )
        else:
            first[key] = run["index"]
    return problems


def read_runs(doc, problems, period):
    """Return the run records as a list of dicts, with the times parsed."""
    value = doc.get("runs")
    if not isinstance(value, list):
        problems.append("runs is missing or is not a list. Send an empty list when there are no run records")
        return []
    as_of = period[1] if period else None
    runs = []
    for index, item in enumerate(value):
        where = f"runs[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        good = True
        workflow = item.get("workflow")
        if not isinstance(workflow, str) or not workflow.strip():
            problems.append(f"{where}.workflow is missing or empty")
            good = False
        run_key = item.get("run_key")
        if isinstance(run_key, bool) or not isinstance(run_key, (str, int)) or str(run_key).strip() == "":
            problems.append(f"{where}.run_key is missing or empty")
            good = False
        started = finished = scheduled = None
        try:
            started = parse_time(item.get("started_at"), f"{where}.started_at")
        except InputProblem as problem:
            problems.append(str(problem))
            good = False
        finished, valid = read_optional_time(item, "finished_at", where, problems)
        good = good and valid
        manual = "scheduled_for" in item and item["scheduled_for"] is None
        scheduled, valid = read_optional_time(item, "scheduled_for", where, problems)
        good = good and valid
        status_problems = check_run_status(item.get("status"), item.get("finished_at") is not None, where)
        problems.extend(status_problems)
        good = good and not status_problems
        attempts = item.get("attempts")
        if attempts is not None and (isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1):
            problems.append(f"{where}.attempts is not a whole number of 1 or more: {shown(attempts)}")
            good = False
        open_step = item.get("open_step")
        if open_step is not None and not isinstance(open_step, str):
            problems.append(f"{where}.open_step is not text: {shown(open_step)}")
            good = False
        if good:
            problems.extend(check_run_times(started, finished, as_of, where))
            runs.append(
                {
                    "index": index,
                    "workflow": workflow,
                    "run_key": run_key,
                    "scheduled": scheduled,
                    "manual": manual,
                    "started_at": started,
                    "finished_at": finished,
                    "status": item["status"],
                    "attempts": attempts,
                    "open_step": open_step,
                }
            )
    problems.extend(check_duplicate_runs(runs))
    return runs


def runs_on(schedule, day):
    """A schedule with weekdays runs only on those local days."""
    return schedule["weekdays"] is None or day.weekday() in schedule["weekdays"]


def occurrences_between(schedule, start, end):
    """Every scheduled time of one schedule from start to end, both included, in order."""
    zone = schedule["zone"]
    day = start.astimezone(zone).date() - DAY
    last_day = end.astimezone(zone).date() + DAY
    found = []
    while day <= last_day:
        if runs_on(schedule, day):
            for hour, minute in schedule["clocks"]:
                moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
                if start <= moment <= end:
                    found.append(moment)
        day += DAY
    return found


def is_judged(due, check_from, as_of):
    """A time is judged by the one check whose period holds its deadline, or for an unmatched time its first start."""
    return check_from < due <= as_of


def occurrences_to_check(schedule, check_from, as_of):
    """Every scheduled time whose deadline falls in the period, not only the newest one."""
    due = timedelta(seconds=schedule["due_within_seconds"])
    return [
        moment
        for moment in occurrences_between(schedule, check_from - due, as_of)
        if is_judged(moment + due, check_from, as_of)
    ]


def previous_occurrence(schedule, moment):
    """The last scheduled time before moment."""
    return occurrences_between(schedule, moment - SEARCH, moment - TICK)[-1]


def next_occurrence(schedule, moment):
    """The first scheduled time after moment."""
    return occurrences_between(schedule, moment + TICK, moment + SEARCH)[0]


def is_scheduled_time(schedule, moment):
    return bool(occurrences_between(schedule, moment, moment))


def run_belongs(started, previous, scheduled, following):
    """A run matched by its start counts for the latest scheduled time at or before its start."""
    return scheduled <= started < following


def counts_for(run, previous, scheduled, following):
    """A run with a scheduled_for counts for that time only. Any other run counts by its start."""
    if run["scheduled"] is not None:
        return run["scheduled"] == scheduled
    return run_belongs(run["started_at"], previous, scheduled, following)


def unmatched_runs(schedule, runs):
    """Runs whose scheduled_for is not a time of their schedule, so they count for no time."""
    return [run for run in runs if run["scheduled"] is not None and not is_scheduled_time(schedule, run["scheduled"])]


def unmatched_groups(schedule, runs):
    """The unmatched runs of a schedule, one group for each scheduled_for, so that one time gives one alarm."""
    groups = {}
    for run in unmatched_runs(schedule, runs):
        groups.setdefault(run["scheduled"], []).append(run)
    return list(groups.items())


def unmatched_judged(schedule, scheduled, group, check_from, as_of):
    """An unmatched time is judged once, by the check whose period holds the first start of its runs.

    Its deadline does not decide. A run can start after its deadline, and then
    after the check whose period holds the deadline, so that check has no
    record of it. Each start falls in exactly one period of back-to-back checks.
    """
    return is_judged(min(run["started_at"] for run in group), check_from, as_of)


def schedule_times(schedule):
    """The times of a schedule as the list writes them, for a message."""
    clocks = ", ".join(f"{hour:02d}:{minute:02d}" for hour, minute in schedule["clocks"])
    text = f"daily_at {clocks} at utc_offset {schedule['utc_offset']}"
    if schedule["weekdays"] is not None:
        text += " on " + ", ".join(WEEKDAYS[day] for day in sorted(schedule["weekdays"]))
    return text


def unmatched_text(schedule, scheduled, group):
    """What the unmatched runs for one time are, for their alarm or their note. Every run key is named."""
    if len(group) == 1:
        who, count = f"{group[0]['run_key']} is", "it counts"
    else:
        keys = ", ".join(str(run["run_key"]) for run in group)
        who, count = f"{len(group)} runs ({keys}) are", "they count"
    return (
        f"{schedule['workflow']}: {who} scheduled for {utc_text(scheduled)}, which is not "
        f"one of its scheduled times ({schedule_times(schedule)}), so {count} for none"
    )


def unmatched_alarm(schedule, scheduled, group):
    """Runs for a time that their schedule does not have, whatever their status, mean that the engine and the list disagree."""
    return {
        "code": "unmatched_run",
        "workflow": schedule["workflow"],
        "scheduled_for": utc_text(scheduled),
        "message": (
            f"{unmatched_text(schedule, scheduled, group)}. The engine and the schedule list disagree. "
            f"Check daily_at, utc_offset and weekdays against the engine"
        ),
    }


def is_finished(run):
    """A run has finished only when its record has a finish time, whatever its status says."""
    return run["finished_at"] is not None


def succeeded(run):
    return is_finished(run) and run["status"] == "succeeded"


def ended_incomplete(run):
    """A run that finished and sent its report, but that ended incomplete, because its list of findings or its finding history has a gap (#418, #494)."""
    return is_finished(run) and run["status"] == "incomplete"


def is_manual(run):
    """A record with scheduled_for null is a run started by hand."""
    return run["manual"]


def on_time(run, due):
    """A run that finishes at the deadline itself is on time."""
    return run["finished_at"] <= due


def more_than_one_success(successes):
    """A second successful run may have done the work twice."""
    return len(successes) > 1


def occurrence_state(runs, due):
    """The state of one scheduled time whose deadline has passed, from the runs that count for it."""
    if any(not is_finished(run) for run in runs):
        return "did_not_finish"
    successes = [run for run in runs if succeeded(run)]
    if more_than_one_success([run for run in successes if not is_manual(run)]):
        return "ran_twice"
    if successes:
        first = min(successes, key=lambda run: run["finished_at"])
        return "ok" if on_time(first, due) else "late"
    if not runs:
        return "missed"
    if any(ended_incomplete(run) for run in runs):
        return "incomplete"
    return "failed"


def alarm_message(state, workflow, scheduled, due, runs):
    """One line that says what went wrong at one scheduled time."""
    when = f"{workflow}: the run for {utc_text(scheduled)}"
    if state == "missed":
        return f"{when} did not start. It was due to finish by {utc_text(due)}"
    if state == "did_not_finish":
        run = min((run for run in runs if not is_finished(run)), key=lambda run: run["started_at"])
        step = f", stopped in {run['open_step']}," if run["open_step"] else ""
        text = (
            f"{when} has not finished: {run['run_key']} started at {utc_text(run['started_at'])}{step} "
            f"and has no finish time. It was due to finish by {utc_text(due)}"
        )
        done = [str(other["run_key"]) for other in runs if succeeded(other)]
        if done:
            text += f". {', '.join(done)} succeeded for this time too, so the work may be done twice"
        return text
    if state == "incomplete":
        last = max((run for run in runs if ended_incomplete(run)), key=lambda run: run["finished_at"])
        return (
            f"{when} finished at {utc_text(last['finished_at'])} ({last['run_key']}), but it ended incomplete: "
            f"its list of findings or its finding history has a gap, and the report says which"
        )
    if state == "failed":
        attempts = sum(run["attempts"] or 1 for run in runs)
        return f"{when} failed. {attempts} attempt(s) ran and none succeeded"
    if state == "late":
        first = min((run for run in runs if succeeded(run)), key=lambda run: run["finished_at"])
        return (
            f"{when} finished at {utc_text(first['finished_at'])} ({first['run_key']}), "
            f"{seconds_between(due, first['finished_at'])} s after it was due"
        )
    keys = ", ".join(str(run["run_key"]) for run in runs if succeeded(run) and not is_manual(run))
    return f"{when} succeeded more than once ({keys}). The work may have been done twice"


def pause_in_force(schedule, moment):
    """A pause holds every moment before paused_until."""
    return schedule["paused_until"] is not None and moment < schedule["paused_until"]


def active_at(schedule, moment):
    """A schedule expects no run before its active_from."""
    return schedule["active_from"] is None or moment >= schedule["active_from"]


def expected_at(schedule, moment):
    """A run is expected when the schedule is on and active, and no pause holds the time."""
    return schedule["enabled"] and active_at(schedule, moment) and not pause_in_force(schedule, moment)


def reported(expected, counted):
    """A time that is not expected is still judged when a run counts for it."""
    return expected or bool(counted)


def disabled_alarm(schedule, as_of):
    """A switched-off schedule runs nothing, and nothing is quiet, unless a pause holds it."""
    if schedule["enabled"] or pause_in_force(schedule, as_of):
        return None
    return {
        "code": "schedule_off",
        "workflow": schedule["workflow"],
        "scheduled_for": None,
        "message": (
            f"{schedule['workflow']}: the schedule is switched off, so no run is expected. "
            f"Take it off the list, or set paused_until, if that is meant"
        ),
    }


def unexpected_workflows(schedules, runs):
    """Workflows that have runs but no schedule. A name here is often a name spelled two ways."""
    return sorted({run["workflow"] for run in runs} - {schedule["workflow"] for schedule in schedules})


def continue_for(status):
    """The workflow goes on only when the check judged the period and found nothing."""
    return status == "empty"


def capped(messages):
    """At most MAX_MESSAGES lines, and a count of the rest."""
    if len(messages) <= MAX_MESSAGES:
        return list(messages)
    return list(messages[:MAX_MESSAGES]) + [f"{len(messages) - MAX_MESSAGES} more problem(s) not shown"]


def failure_document(status, messages):
    """The output when the check checked nothing: the input was not valid, or the check failed."""
    return {
        "status": status,
        "continue": False,
        "alarm": True,
        "occurrences": [],
        "alarms": [],
        "paused": [],
        "unread_workflows": [],
        "unmatched_runs": [],
        "unexpected_workflows": [],
        "messages": capped(messages),
    }


def evaluate(doc):
    """Return the output document for one input document."""
    if not isinstance(doc, dict):
        return failure_document("precondition", ["the input is not a JSON object"])
    error = read_error_message(doc)
    if error is not None:
        return failure_document("unavailable", [f"the run records could not be read: {error}"])
    problems = []
    period = read_period(doc, problems)
    schedules = read_schedules(doc, problems)
    runs = read_runs(doc, problems, period)
    unread = workflow_read_errors(doc, {schedule["workflow"] for schedule in schedules}, problems)
    if problems or period is None:
        return failure_document("precondition", problems or ["the period is not valid"])

    check_from, as_of, judge_until = period
    occurrences = []
    alarms = []
    paused = []
    unmatched = []
    notes = []
    for schedule in schedules:
        workflow = schedule["workflow"]
        off = disabled_alarm(schedule, as_of)
        if off is not None:
            alarms.append(off)
        if pause_in_force(schedule, as_of):
            paused.append(
                {
                    "workflow": workflow,
                    "paused_until": utc_text(schedule["paused_until"]),
                    "pause_reason": schedule["pause_reason"],
                }
            )
        if workflow in unread:
            notes.append(f"{workflow}: the run records could not be read, so no time was judged: {unread[workflow]}")
            continue
        own_runs = sorted(
            (run for run in runs if run["workflow"] == workflow),
            key=lambda run: (run["started_at"], run["index"]),
        )
        for run in unmatched_runs(schedule, own_runs):
            unmatched.append(
                {"workflow": workflow, "run_key": run["run_key"], "scheduled_for": utc_text(run["scheduled"])}
            )
        for scheduled, group in unmatched_groups(schedule, own_runs):
            if unmatched_judged(schedule, scheduled, group, check_from, judge_until):
                alarms.append(unmatched_alarm(schedule, scheduled, group))
            else:
                first = min(run["started_at"] for run in group)
                if first > judge_until:
                    # The check that reads the ledger leaves what started after its read began to the next check (#497).
                    when = f"is after {utc_text(judge_until)}, the end of the times this check judges, so a later check raises unmatched_run"
                else:
                    when = "is before this period, so an earlier check raises unmatched_run"
                notes.append(f"{unmatched_text(schedule, scheduled, group)}. Its first start {utc_text(first)} {when}")
        for scheduled in occurrences_to_check(schedule, check_from, judge_until):
            previous = previous_occurrence(schedule, scheduled)
            following = next_occurrence(schedule, scheduled)
            counted = [run for run in own_runs if counts_for(run, previous, scheduled, following)]
            expected = expected_at(schedule, scheduled)
            if not reported(expected, counted):
                continue
            due = scheduled + timedelta(seconds=schedule["due_within_seconds"])
            state = occurrence_state(counted, due)
            occurrences.append(
                {
                    "workflow": workflow,
                    "scheduled_for": utc_text(scheduled),
                    "due_by": utc_text(due),
                    "state": state,
                    "expected": expected,
                    "runs": [run["run_key"] for run in counted],
                }
            )
            if state != "ok":
                alarms.append(
                    {
                        "code": state,
                        "workflow": workflow,
                        "scheduled_for": utc_text(scheduled),
                        "message": alarm_message(state, workflow, scheduled, due, counted),
                    }
                )

    unexpected = unexpected_workflows(schedules, runs)
    if unexpected:
        notes.append(f"runs exist for workflows that have no schedule: {', '.join(unexpected)}")
    if unread:
        status = "unavailable"
    elif alarms:
        status = "ok"
    else:
        status = "empty"
    if not occurrences and not alarms and not unread:
        notes.append(
            f"no scheduled time has its deadline after {utc_text(check_from)} and by {utc_text(judge_until)}, "
            f"so no time was judged in this period"
        )
    return {
        "status": status,
        "continue": continue_for(status),
        "alarm": status != "empty",
        "check_from": utc_text(check_from),
        "as_of": utc_text(as_of),
        "occurrences": occurrences,
        "alarms": alarms,
        "paused": paused,
        "unread_workflows": sorted(unread),
        "unmatched_runs": unmatched,
        "unexpected_workflows": unexpected,
        "messages": capped([alarm["message"] for alarm in alarms] + notes),
    }


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def main(argv=None, stdin=None, stdout=None):
    """Run the check. Every failure, including a failure of the check, raises the alarm."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if len(argv) > 2:
            output = failure_document("precondition", ["usage: python alarm.py [input.json]"])
        else:
            if len(argv) == 2:
                with open(argv[1], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            try:
                doc = json.loads(decode(data))
            except ValueError as error:
                output = failure_document("precondition", [f"the input is not JSON: {error}"])
            else:
                output = evaluate(doc)
    except OSError as error:
        output = failure_document("precondition", [f"cannot read the input: {error.strerror}"])
    except Exception as error:
        output = failure_document("error", [f"the check failed: {type(error).__name__}: {error}"])
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output.get("continue") is True and output.get("alarm") is False else 1


if __name__ == "__main__":
    raise SystemExit(main())
