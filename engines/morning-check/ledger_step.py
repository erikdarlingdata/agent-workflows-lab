"""The two steps that call the run ledger (components/run-ledger) for the morning check.

    python engines/morning-check/ledger_step.py run-ledger < input.json
    python engines/morning-check/ledger_step.py write-report-with-ledger < input.json

The wiring holds no logic, so the decisions of the ledger are mapped here, in tested code. Each call runs one stored procedure
through `sqlcmd` with `-b -h -1 -l 15 -t 30 -s ~`, so an error of the procedure is a non-zero exit code. Every
value that goes into the T-SQL must match VALUE_RULE, or the step answers `precondition` and sends nothing, so no quote can
reach the query. A time goes in as a time that this step formats itself.

The settings come from the config of the runner (mc_common.load_runner_config): ledger_server, ledger_database, ledger_login,
ledger_password_command and ledger_sqlcmd (the sqlcmd to run, null for the first one on the PATH). With no ledger_login the
call uses Windows authentication (-E). With a login, the sqlcmd must take the password from SQLCMDPASSWORD: the ODBC sqlcmd does. The Go
sqlcmd (v1.9.0) does when it has no saved configuration, but with a saved configuration whose current context holds a SQL user the
login failed, so ledger_sqlcmd can name the ODBC one when the Go one comes first on the PATH. The password is read by running
ledger_password_command (a list, the first line of its output). It goes only in SQLCMDPASSWORD of the sqlcmd child process,
never on a command line, never in the environment of the runner (which reaches every step), and never in an answer.

run-ledger
    call          start_run, finish_run, begin_step or finish_step (required). begin_step and finish_step are for an effect key
                  that the engine names (the on-call submit, #133): begin_step takes step_name (VALUE_RULE), effect_key
                  (VALUE_RULE), stale_after_seconds (a whole number, 1 to 86400) and take_over_stale (0 or 1), and answers
                  decision and attempts, with continue true only for the decision `go`. finish_step takes effect_key, attempt
                  (the number that begin_step gave, a whole number from 1 to 1000000) and step_status (finished or failed), and
                  answers ok with continue true, or error with continue false when the ledger refuses it. A bool is not a whole
                  number for these fields.
    run_key       the key of this run, VALUE_RULE (required)
    workflow_name optional, VALUE_RULE, default morning-check
    scheduled_for start_run only, optional: the time the schedule meant, with an offset or Z. Null for a manual run
    started_by    start_run only, optional: schedule, manual or retry. Default manual when scheduled_for is null, else schedule
    run_status    finish_run, old form (required there): succeeded, failed or incomplete (the report went out, but its list of
                  findings was incomplete, #418). The caller picked the word, and the step sends it as given.
    stop, report, outcomes
                  finish_run, new form (#155): `stop` is {step, status, outcome} or null, `report` the answer of the report
                  step or null (both keys are required, null when there is none), `outcomes` an optional list of per-item
                  outcome words (not empty). With none of the three the call is the old form. Both forms at once is a
                  precondition. The step picks run_status by pick_run_status, one table, written in the README of the
                  morning check (the part on the run ledger).
    Output: status, continue, call, decision (start_run), run_key, started_by (start_run), run_status (finish_run),
            table_row (finish_run, new form: the row of the table that gave the word), messages.
    ok            start_run gave started, restarted or resumed, or finish_run ended the run: continue is true.
                  start_run gave already_succeeded: this run key already ended as succeeded, so the work is done. The step did
                  its job, status is ok and continue is false, and nothing must run.
    precondition  the input is not valid, or the settings are not (a login with no password command).
    unavailable   sqlcmd is not on the PATH, the password command did not give a password, or the call timed out.
    error         the ledger refused the call or answered something else than one row. continue is false.

write-report-with-ledger
    The input of write_report.py, and
    ledger_run_key  the run key that start_run got (required)
    rerun           optional, a whole number from 1 to 9. It adds :r<n> to the effect key, so that a person who moved the
                    files of a night out can write the night again.
    Claims the effect `write-report:<window key>[:r<n>]` with begin_step (stale after 600 s, take over a stale claim, which is
    safe because write_report keys its files by the window and never replaces one), runs write_report only for `go`, and ends
    the claim with finish_step: `finished` when write_report answered status ok and `differs` is false, otherwise `failed`.
    Output: the output of write_report.py, and `ledger` {decision, attempts, holder_run_key}, and `history_failed` (true when the
    history step ran and did not leave a history, by write_report.history_failed: a `precondition`, an `error`, or `unavailable`
    or `not_collected` with `stored` false), and `findings_complete`: true when
    the build went on (write_report.build_went_on: the step runner's whole answer with the exit code that mc_common.main gives
    for the output, 0 for `continue` true and 1 for false, so a clean night is exit code 1 and is complete, or a bare output,
    with a status of ok or empty and `continue` a boolean, true for ok, and for empty no finding in `findings`) and no pair of server and category of `servers` is
    missing from the four lists of the build (write_report.findings_gap), false for any other build, including a build with status ok that did not go on and one that is not an object (#418, #431, #430 item 8).
    For an already_done answer it is read from the report on disk, which that call keeps: true when the json holds
    `findings_complete` the boolean true, false when the json cannot be read or has no such field. The findings part of it is the
    rule of the banner "The list of findings is incomplete". The field is on every answer of this step. The last
    step of an engine passes run_status succeeded to finish_run only when it is true, and incomplete otherwise (a missing field
    included), so the ledger and the missed-run alarm do not read a night with a gap as a clean one. The answer's field is also
    false when `history_failed` is true, so a history that could not be stored ends the night as incomplete (#494 item 5). So the
    answer's field is the word of the whole night (the findings or the history), and only the `findings_complete` of the report
    json (the banner's rule) is the findings alone.
    already_done  an earlier call finished this effect. Nothing is written. status ok, continue true, written false,
                  already_written true, and md_path and json_path name the files of that night. When either file is not in the
                  report folder, nothing is written and the answer is status error, continue false: the message names the run
                  that holds the claim and says to send a rerun number that the night has not used.
    in_progress   another call holds the claim. Nothing is written. status unavailable, continue false.
    anything else (a ledger error, a timeout, no sqlcmd, `stale`) writes nothing and stops: continue is false. The step always
                  sends take_over_stale 1, so a claim older than 600 s is taken over and written, and `stale` comes back only
                  when two calls race for the same old claim.
    If finish_step fails after a write, the report is on disk and the claim stays started: status error, continue false.
"""
import json
import locale
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mc_common as mc  # noqa: E402
import step_records  # noqa: E402
import write_report  # noqa: E402
from write_report import findings_complete  # noqa: E402

VALUE_RULE = re.compile(r"[A-Za-z0-9:._+-]{1,200}")
# The end statuses that finish_run takes. incomplete (#418): the report went out, but its list of findings or its finding history has a gap (#494).
RUN_END_STATUSES = ("succeeded", "failed", "incomplete")
# The finish_run table (#155, part 3 of #148). The six words of CONTRIBUTING.md, as the runner gives them.
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
# A stop with one of these is a clean end (GW5 on #148, R1 on #126). Any other status is a failure (GW9).
CLEAN_STOP_STATUSES = ("ok", "empty")
# The outcome words of an item that end the run succeeded. On-call: submitted and already_submitted (R5 on #126). Change review:
# noted, already_noted, already_reviewed, too_recent and no_change (CR6 and CR7 on #147 section 2: a set that an earlier run noted, a
# set too recent to review and a server with no change are clean ends, and the flow sends the words of the table as they are).
CLEAN_OUTCOMES = {
    "oncall": ("submitted", "already_submitted"),
    "change-review": ("noted", "already_noted", "already_reviewed", "too_recent", "no_change"),
}
# The on-call words that end the run incomplete (R5 on #126): a stop after the claim and before the submit. They are the outcomes
# whose R1 row has status ok or empty (no_request, claim_refused, already_succeeded) and submit_in_progress (begin_step answered
# in_progress or stale: another run holds the submit, which is not an error). Any other word, an unknown word included, ends it
# failed: error, unavailable and precondition are the failures. This table matches oc_common.ledger_end of the on-call steps, and
# engines/oncall/tests/test_oncall_steps.py (TheEnds) runs both on every stop of the flow driver and requires the same end.
INCOMPLETE_OUTCOMES = {
    "oncall": ("no_request", "claim_refused", "already_succeeded", "submit_in_progress"),
    "change-review": (),  # a held set ends the run failed, as CR6a on #147 rules: the ledger refuses incomplete while this run holds the claim
}
# The workflows that have a report step, which runs after start_run on every path (rule 5 of #148). For them a run with no report
# is not a clean end.
REPORT_WORKFLOWS = ("morning-check", "oncall")
NEW_FORM_FIELDS = ("stop", "report", "outcomes")
# A character that no key, name or time holds, and that a command file (.cmd) does not read as a pipe.
COLUMN_SEPARATOR = "~"
SQLCMD_ARGS = ["-b", "-h", "-1", "-l", "15", "-t", "30", "-s", COLUMN_SEPARATOR]
# A call that outlives sqlcmd's own limits (login 15 s, query 30 s) is stuck, and its outcome is unknown.
CALL_TIMEOUT_SECONDS = 60
# The password command reads a file or asks a vault, so a longer wait is a stuck command. The limit of the runner for a step
# (steps.json) must stay above the sum of the waits inside it: one call is this limit plus CALL_TIMEOUT_SECONDS, and
# write-report-with-ledger makes two calls and the write, so a stuck call ends here with its own message and not as a
# stop of the runner (#39).
PASSWORD_COMMAND_TIMEOUT_SECONDS = 10
PASSWORD_ENV = "SQLCMDPASSWORD"
STALE_AFTER_SECONDS = 600
STARTED_BY = ("schedule", "manual", "retry")
START_DECISIONS = ("started", "restarted", "resumed")
# The number of columns of the result row of each procedure (install.sql of the run-ledger), after `status`.
ROW_FIELDS = {"start_run": 8, "finish_run": 4, "begin_step": 7, "finish_step": 4}


class LedgerFailure(Exception):
    """A call that did not give a usable answer. `word` is the status word of the step."""

    def __init__(self, word, message):
        super().__init__(message)
        self.word = word
        self.message = message


def stop(word, message, **more):
    return {"status": word, "continue": False, **more, "messages": [message]}


def check_value(name, value):
    if not isinstance(value, str) or not VALUE_RULE.fullmatch(value):
        raise ValueError(f"{name} must be 1 to 200 letters, digits, or the characters : . _ + -")
    return value


def tsql_time(value):
    """A time for a datetimeoffset parameter, as text that this step formats: 2026-12-05T07:00:00+00:00."""
    return "'" + mc.parse_time(value, require_offset=True).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00'"


def n(text):
    return "N'" + text + "'"


def read_password(settings):
    """The password, from ledger_password_command, or None when there is no login. Raises LedgerFailure."""
    login, command = settings.get("ledger_login"), settings.get("ledger_password_command")
    if not login:
        return None
    if not (isinstance(command, list) and command and all(isinstance(c, str) for c in command)):
        raise LedgerFailure("precondition", "ledger_login is set, so ledger_password_command must be a command as a list")
    try:
        r = subprocess.run(command, capture_output=True, timeout=PASSWORD_COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LedgerFailure("unavailable", f"the ledger password command did not run: {e.__class__.__name__}") from None
    try:
        # Bytes, decoded here with the encoding that text=True used: text=True would raise a UnicodeDecodeError that names a
        # byte of the output and its place, and the step would put that text in its messages.
        text = r.stdout.decode(locale.getpreferredencoding(False))
    except UnicodeDecodeError:
        raise LedgerFailure("unavailable", "the ledger password command gave output that could not be decoded") from None
    lines = text.strip().splitlines()
    if r.returncode != 0 or not lines or not lines[0].strip():
        raise LedgerFailure("unavailable", f"the ledger password command gave no password (exit code {r.returncode})")
    return lines[0].strip()


def command_line(exe, settings, password, tsql):
    """The sqlcmd command. The password is never in it: with a login, sqlcmd reads it from SQLCMDPASSWORD."""
    command = [exe, "-S", settings["ledger_server"], "-d", settings["ledger_database"]]
    command += ["-U", settings["ledger_login"]] if password is not None else ["-E"]
    return command + SQLCMD_ARGS + ["-Q", "SET NOCOUNT ON; " + tsql]


def child_env(password):
    """The environment of the sqlcmd child, and of nothing else: a copy, with the password only when there is a login."""
    env = dict(os.environ)
    env.pop(PASSWORD_ENV, None)
    if password is not None:
        env[PASSWORD_ENV] = password
    return env


def call_failed(returncode):
    return returncode != 0


def error_lines(text):
    """The first two non-empty lines of an error. For an error of a procedure the first line is only the header
    (Msg 50032, Level 16, ...) and the reason is on the next."""
    return " ".join([line.strip()[:200] for line in text.splitlines() if line.strip()][:2]) or "no output"


def parse_row(text, procedure):
    """The fields after `status` of the one result row of the answer. sqlcmd pads each column, so the fields are stripped
    one by one. Raises LedgerFailure when there is not exactly one row, or it has not the columns of the procedure."""
    fields = [[f.strip() for f in line.split(COLUMN_SEPARATOR)] for line in text.splitlines() if COLUMN_SEPARATOR in line]
    rows = [f for f in fields if f[0] == "ok"]
    if len(rows) != 1 or len(rows[0]) != 1 + ROW_FIELDS[procedure]:
        raise LedgerFailure("error", f"{procedure} did not answer with one result row")
    return rows[0][1:]


def sqlcmd_call(procedure, tsql, settings):
    """Runs one T-SQL batch and returns the fields of its result row, after `status`. Raises LedgerFailure."""
    for key in ("ledger_server", "ledger_database"):
        if not isinstance(settings.get(key), str) or not settings[key].strip():
            raise LedgerFailure("precondition", f"{key} of the runner config must be a non-empty string")
    exe = settings.get("ledger_sqlcmd") or shutil.which("sqlcmd")
    if not exe:
        raise LedgerFailure("unavailable", "sqlcmd was not found on the PATH")
    password = read_password(settings)
    try:
        r = subprocess.run(command_line(exe, settings, password, tsql), capture_output=True, timeout=CALL_TIMEOUT_SECONDS,
                           env=child_env(password))
    except subprocess.TimeoutExpired:
        raise LedgerFailure("unavailable", f"{procedure} timed out after {CALL_TIMEOUT_SECONDS} s, so its outcome is unknown") from None
    except OSError as e:
        raise LedgerFailure("unavailable", f"sqlcmd did not run: {e.__class__.__name__}") from None
    text = (r.stdout + r.stderr).decode("utf-8", errors="replace")
    if call_failed(r.returncode):
        raise LedgerFailure("error", f"{procedure} failed with exit code {r.returncode}: {error_lines(text)}")
    return parse_row(text, procedure)


def report_went_on(report):
    """The report step's answer is a run that went on when the runner's exit code is 0 and its output is an object with a status
    word and the boolean true for continue, as LangGraph's goes_on reads it (n8n's "Report written?" reads continue alone). The exit
    code counts only as an int that is not a bool: False and 0.0 equal 0 and are not an exit code (field-1, review of PR 160)."""
    output, code = report.get("output"), report.get("exit_code")
    return (isinstance(code, int) and not isinstance(code, bool) and code == 0 and isinstance(output, dict) and output.get("status") in STATUS_WORDS
            and output.get("continue") is True)


def findings_are_complete(report):
    """Only the boolean true counts, as in the three wirings (#418): false, null, "true", 1 and a missing field do not."""
    return report["output"].get("findings_complete") is True


def outcomes_end(outcomes, workflow):
    """The end word for a list of outcomes. An empty list, an item that is not a word of the workflow, and a word that fails the run
    all end it failed, so a stop of one item of a for_each (outcome null) ends the run failed (M1 of the review of PR 160). Else
    incomplete when any word is an incomplete one, else succeeded."""
    clean, incomplete = CLEAN_OUTCOMES[workflow], INCOMPLETE_OUTCOMES.get(workflow, ())
    if not outcomes or not all(isinstance(o, str) and (o in clean or o in incomplete) for o in outcomes):
        return "failed"
    return "incomplete" if any(o in incomplete for o in outcomes) else "succeeded"


def pick_run_status(doc, workflow):
    """The word for finish_run from `stop`, `report` and `outcomes`, and the name of the table row that gave it. The first row that
    matches wins. Raises ValueError for an input that is not valid. This is the one table, and the README of the morning check
    lists it.

      stop_failed    a stop with any status but ok or empty, a runner-made stop (error, unavailable, a 429, outcome null) included
                     -> failed (rule 6 and GW9 of #148)
      report_failed  a report that did not go on -> failed (the wirings end that night failed)
      outcomes       a list of outcomes, by outcomes_end: every word in CLEAN_OUTCOMES[workflow] -> succeeded, any word in
                     INCOMPLETE_OUTCOMES (on-call, R5 on #126) and no failing one -> incomplete, an empty list, an item that is not
                     a word of the workflow or any other word -> failed (CR6a and CR7 on #147 for change-review: held is such a
                     word, and change review never ends incomplete)
      stop_outcome   on-call only, no outcomes, a report that went on and a stop with ok or empty: the stop's outcome by outcomes_end,
                     so a word of no table and null -> failed (GW32, GW33 point 2 on #148)
      went_on        on-call only, no outcomes, a report that went on and no stop -> succeeded: a file's flow sends stop null when every
                     entry went on (GW33 point 1 on #148)
      report_outcomes  change-review only, no outcomes and a report that went on: the `outcomes` list of the report's output by
                     outcomes_end, and failed when that list is missing or not a list (#147 part 9a: a file's flow sends {stop, report},
                     and the run report step builds the list of words)
      report_ok     a report that went on: findings_complete the boolean true -> succeeded, otherwise incomplete (the three wirings)
      no_report      a stop with ok or empty and no report, for a workflow with a report step (REPORT_WORKFLOWS) -> failed: the
                     report step runs after start_run on every path, so its answer is missing
      clean_stop     a stop with ok or empty, no report and no outcomes, for a workflow with no report step -> succeeded (GW5)
      nothing_ran    no stop, no report and no outcomes -> failed: nothing says the run's work happened

    The words are only succeeded, failed and incomplete. The ledger refuses succeeded and incomplete while the run has a started
    step (error 50022) and refuses any other end word for a run that already ended (50023). A flow that leaves a claim started, as
    change review does for a note that was not written, has that as a stop or an outcome that is not clean, so the table gives
    failed there, and the ledger takes failed."""
    stop, report, outcomes = doc.get("stop"), doc.get("report"), doc.get("outcomes")
    if "stop" not in doc or "report" not in doc:
        raise ValueError("stop and report are both required with the new form of finish_run, null when there is none")
    if stop is not None and not isinstance(stop, dict):
        raise ValueError("stop must be an object {step, status, outcome} or null")
    if report is not None and not isinstance(report, dict):
        raise ValueError("report must be the answer of the report step, an object, or null")
    if outcomes is not None:
        if workflow not in CLEAN_OUTCOMES:
            raise ValueError("outcomes is for the workflow oncall or change-review, not " + workflow)
        if not isinstance(outcomes, list):
            raise ValueError("outcomes must be a list of outcome words")
    if stop is not None and stop.get("status") not in CLEAN_STOP_STATUSES:
        return "failed", "stop_failed"
    if report is not None and not report_went_on(report):
        return "failed", "report_failed"
    if outcomes is not None:
        return outcomes_end(outcomes, workflow), "outcomes"
    # GW32 on #148: a file's on-call flow sends {stop, report} and no `outcomes` (a file cannot build a list of words). The report
    # step of on-call has no findings_complete, so report_ok below would end every submitted run incomplete. The outcome of a clean
    # stop decides, by outcomes_end, as it does in the outcomes row: a word of no table, and null, end the run failed (GW33 point 2).
    if outcomes is None and report is not None and workflow == "oncall" and isinstance(stop, dict):
        return outcomes_end([stop.get("outcome")], workflow), "stop_outcome"
    # GW33 point 1: a file's flow sends stop null when every entry went on, so a report that went on with no stop and no outcomes is
    # a run that went through. In a file a stop is the only way a run ends early. For on-call alone: the morning check keeps report_ok.
    if outcomes is None and report is not None and workflow == "oncall" and stop is None:
        return "succeeded", "went_on"
    # #147 part 9a: a file's change review flow sends {stop, report} and no `outcomes`. The run report step answers the list of the
    # words of the run (cr_write_run_report), so that list decides, by outcomes_end. A report with no list ends the run failed.
    if outcomes is None and report is not None and workflow == "change-review":
        words = report["output"].get("outcomes")
        return (outcomes_end(words, workflow) if isinstance(words, list) else "failed"), "report_outcomes"
    if report is not None:
        return ("succeeded" if findings_are_complete(report) else "incomplete"), "report_ok"
    if stop is not None and workflow in REPORT_WORKFLOWS:
        return "failed", "no_report"
    if stop is not None:
        return "succeeded", "clean_stop"
    return "failed", "nothing_ran"


def whole_number(name, value, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return value


def effect_call(doc, call, run_key, settings):
    """begin_step and finish_step for an effect key that the engine names (the on-call submit, #133). begin_step: step_name,
    effect_key, stale_after_seconds (1 to 86400) and take_over_stale (0 or 1). It goes on (continue true) only for the decision `go`,
    with `attempts` for finish_step; any other decision is status ok, continue false, and the engine reads `decision`. finish_step:
    effect_key, attempt (from begin_step) and step_status (finished or failed)."""
    try:
        # The run key goes into the T-SQL too, so it meets VALUE_RULE here and no caller can skip the check (#191, as run_ledger and
        # cr_claim already check it).
        run_key = check_value("run_key", run_key)
        effect_key = check_value("effect_key", doc.get("effect_key"))
        if call == "begin_step":
            step_name = check_value("step_name", doc.get("step_name"))
            stale = whole_number("stale_after_seconds", doc.get("stale_after_seconds"), 1, 86400)
            take_over = whole_number("take_over_stale", doc.get("take_over_stale"), 0, 1)
            tsql = (f"EXECUTE dbo.run_ledger_begin_step @run_key = {n(run_key)}, @step_name = {n(step_name)}, "
                    f"@effect_key = {n(effect_key)}, @stale_after_seconds = {stale}, @take_over_stale = {take_over};")
        else:
            attempt = whole_number("attempt", doc.get("attempt"), 1, 1000000)
            if doc.get("step_status") not in ("finished", "failed"):
                raise ValueError("step_status must be finished or failed")
            tsql = finish_tsql(run_key, effect_key, attempt, doc["step_status"])
    except ValueError as e:
        return stop("precondition", str(e))
    try:
        fields = sqlcmd_call(call, tsql, settings)
    except LedgerFailure as e:
        return stop(e.word, e.message, call=call)
    if call == "finish_step":
        return {"status": "ok", "continue": True, "call": call, "run_key": run_key, "effect_key": effect_key, "messages": []}
    decision, attempts = fields[0], fields[6]
    attempts = int(attempts) if attempts.isdigit() else None
    return {"status": "ok", "continue": action_of(decision, attempts) == "write", "call": call, "decision": decision,
            "attempts": attempts, "run_key": run_key, "effect_key": effect_key, "messages": []}


def run_ledger(doc, config, settings=None):
    settings = settings if settings is not None else mc.load_runner_config()
    call = doc.get("call")
    try:
        if call not in ("start_run", "finish_run", "begin_step", "finish_step"):
            raise ValueError("call must be start_run, finish_run, begin_step or finish_step")
        run_key = check_value("run_key", doc.get("run_key"))
        if call in ("begin_step", "finish_step"):
            return effect_call(doc, call, run_key, settings)
        workflow = check_value("workflow_name", doc.get("workflow_name", "morning-check"))
        if call == "start_run":
            scheduled_for = doc.get("scheduled_for")
            started_by = doc.get("started_by") or ("manual" if scheduled_for is None else "schedule")
            if started_by not in STARTED_BY:
                raise ValueError("started_by must be schedule, manual or retry")
            tsql = (f"EXECUTE dbo.run_ledger_start_run @workflow_name = {n(workflow)}, @run_key = {n(run_key)}, "
                    f"@scheduled_for = {'NULL' if scheduled_for is None else tsql_time(scheduled_for)}, "
                    f"@started_by = '{started_by}';")
        else:
            table_row = None
            if any(k in doc for k in NEW_FORM_FIELDS):
                if "run_status" in doc:
                    raise ValueError("give run_status, or stop, report and outcomes, not both")
                run_status, table_row = pick_run_status(doc, workflow)
            else:
                run_status = doc.get("run_status")
            if run_status not in RUN_END_STATUSES:
                raise ValueError("run_status must be succeeded, failed or incomplete")
            tsql = f"EXECUTE dbo.run_ledger_finish_run @run_key = {n(run_key)}, @run_status = '{run_status}';"
    except ValueError as e:
        return stop("precondition", str(e))
    try:
        fields = sqlcmd_call(call, tsql, settings)
    except LedgerFailure as e:
        return stop(e.word, e.message, call=call)
    if call == "finish_run":
        done = {"status": "ok", "continue": True, "call": call, "run_key": run_key, "run_status": fields[2], "messages": []}
        return {**done, "table_row": table_row} if table_row else done
    decision = fields[0]
    if decision in START_DECISIONS:
        return {"status": "ok", "continue": True, "call": call, "decision": decision, "run_key": run_key,
                "started_by": fields[7], "messages": []}
    if decision == "already_succeeded":
        return {"status": "ok", "continue": False, "call": call, "decision": decision, "run_key": run_key,
                "started_by": fields[7],
                "messages": [f"run key {run_key} already ended as succeeded, so this run is stopped before any step"]}
    return stop("error", f"start_run answered the decision {decision[:40]!r}", call=call)


def effect_key_of(doc, config):
    """write-report:<window key>[:r<n>] and the window key. Raises ValueError."""
    if "window_end" in doc:
        window_key = write_report.key_of_window(doc["window_end"], config)
    else:
        window_key = doc.get("run_key")
    check_value("the window key (run_key)", window_key)
    rerun = doc.get("rerun")
    if rerun is None:
        return f"write-report:{window_key}", window_key
    if isinstance(rerun, bool) or not isinstance(rerun, int) or not 1 <= rerun <= 9:
        raise ValueError("rerun must be a whole number from 1 to 9")
    return f"write-report:{window_key}:r{rerun}", window_key


def action_of(decision, attempts):
    """What to do with the decision of begin_step: write (only `go`, and only with the attempt number that finish_step needs),
    skip (already_done: an earlier call wrote it), wait (in_progress: another call holds the claim), or stop (anything else,
    stale included)."""
    if decision == "go" and attempts is not None:
        return "write"
    return {"already_done": "skip", "in_progress": "wait"}.get(decision, "stop")


def step_status_of(out):
    """`finished` for a write that answered status ok, `failed` for anything else. `differs` is status ok and continue false,
    and that call wrote nothing, so its claim must not end as finished: a later call with the files moved out would meet
    already_done and write nothing either. A failed claim is free for the next call, which is safe because write_report
    never replaces a file."""
    return "finished" if out.get("status") == "ok" and out.get("differs") is not True else "failed"


def report_files_are_there(md_path, json_path):
    return md_path.exists() and json_path.exists()


def finish_tsql(ledger_run_key, effect_key, attempts, finished):
    """The finish_step call. `attempts` is the number that begin_step gave, so a call that lost its claim to a later one is refused."""
    return (f"EXECUTE dbo.run_ledger_finish_step @run_key = {n(ledger_run_key)}, @effect_key = {n(effect_key)}, "
            f"@attempt = {attempts}, @step_status = '{finished}';")


def report_on_disk(json_path):
    """The json of the report that went out, or None when it cannot be read or is not an object."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        # ValueError holds JSONDecodeError and UnicodeDecodeError. RecursionError: a json nested too deep for json.loads.
        return None
    return report if isinstance(report, dict) else None


def report_on_disk_is_complete(json_path):
    """Whether the report that went out has a complete list of findings: the `findings_complete` that write_report.py kept in its
    json, from the one rule of the banner (findings_gap, #431). Only the boolean true counts. False when the json cannot be read,
    is not an object or has no such field, which includes a report written before the field existed (#418)."""
    report = report_on_disk(json_path)
    return report is not None and report.get("findings_complete") is True


def history_failed_on_disk(json_path):
    """Whether the history of the report that went out failed, from the `history` that write_report.py kept in its json. A
    report that cannot be read, or has no history, says nothing of it, and the findings word already covers an unreadable json."""
    report = report_on_disk(json_path)
    return report is not None and write_report.history_failed(report.get("history"))


def write_report_with_ledger(doc, config, settings=None, report_dir=None, token_reader=None):
    """The claim, the write and the end of the claim, with `findings_complete` (#418) added to whatever they answer.
    The answer of a call that wrote, or found it could not, takes it from the build of this call. The answer of an
    already_done call takes it from the json on disk, because that call keeps the report of the first attempt, and the
    build of this call is not in that report. The same two sources give `history_failed` (write_report.history_failed), and the
    answer's `findings_complete` is true only when the findings are complete and the history did not fail (#494 item 5)."""
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    if not isinstance(doc, dict):
        # A loop id as the whole `in` reaches the step as a list (#341): answer a status as a bad value does, not an AttributeError.
        # The findings are not complete and the history did not fail, as for a call that stopped before the write.
        return {**stop("precondition", f"the input must be an object of fields (window_end, ledger_run_key and the others), got {type(doc).__name__}"),
                "findings_complete": False, "history_failed": False}
    out = claim_and_write(doc, config, settings, report_dir, token_reader)
    complete = out["findings_complete"] if "findings_complete" in out else findings_complete(doc)
    failed = out["history_failed"] if "history_failed" in out else write_report.history_failed(write_report.history_of(doc.get("history")))
    # The engines end the night from `findings_complete` alone, and they cannot be told another field, so a failed history makes
    # it false here and the night ends as incomplete, not succeeded, and the missed-run alarm hears of it. `history_failed` says
    # which of the two it was (#494 item 5).
    return {**out, "findings_complete": complete and not failed, "history_failed": failed}


def claim_and_write(doc, config, settings=None, report_dir=None, token_reader=None):
    settings = settings if settings is not None else mc.load_runner_config()
    try:
        ledger_run_key = check_value("ledger_run_key", doc.get("ledger_run_key"))
        effect_key, window_key = effect_key_of(doc, config)
    except ValueError as e:
        return stop("precondition", str(e))
    begin = (f"EXECUTE dbo.run_ledger_begin_step @run_key = {n(ledger_run_key)}, @step_name = N'write-report', "
             f"@effect_key = {n(effect_key)}, @stale_after_seconds = {STALE_AFTER_SECONDS}, @take_over_stale = 1;")
    try:
        fields = sqlcmd_call("begin_step", begin, settings)
    except LedgerFailure as e:
        return stop(e.word, e.message)
    decision, holder, attempts = fields[0], fields[2], fields[6]
    ledger = {"decision": decision, "attempts": int(attempts) if attempts.isdigit() else None, "holder_run_key": holder}
    action = action_of(decision, ledger["attempts"])
    if action == "skip":
        _, md_path, json_path, _ = write_report.report_paths(window_key, config, report_dir)
        if not report_files_are_there(md_path, json_path):
            # The claim says the night was written and its files are gone (a person moved them out). continue true here would
            # end the run as succeeded with a report path that names nothing, so the step could not do its job (rule 3).
            return {**stop("error", f"{effect_key} was already done by run {holder}, but its files are not in the report folder, "
                                    "so nothing was written. Send rerun with a number that this night has not used yet, from 1 to 9"),
                    "ledger": ledger}
        return {"status": "ok", "continue": True, "run_key": window_key, "written": False, "already_written": True,
                "differs": False, "md_path": str(md_path), "json_path": str(json_path), "ledger": ledger,
                "findings_complete": report_on_disk_is_complete(json_path),
                "history_failed": history_failed_on_disk(json_path),
                "messages": [f"{effect_key} was already done by run {holder}, so nothing was written. "
                             "To write the night again, move its files out and send rerun with a number that this night has not used yet, from 1 to 9"]}
    if action == "wait":
        return {**stop("unavailable", f"{effect_key} is held by run {holder} and has not ended, so nothing was written"),
                "ledger": ledger}
    if action != "write":
        return {**stop("error", f"begin_step answered the decision {decision[:40]!r}, so nothing was written"), "ledger": ledger}
    own = {k: v for k, v in doc.items() if k not in ("ledger_run_key", "rerun")}
    # The report hides Lite's token in the text of the gates, so the write gets the token reader (#648).
    out = write_report.run(own, config, report_dir, **({"token_reader": token_reader} if token_reader else {}))
    finished = step_status_of(out)
    end = finish_tsql(ledger_run_key, effect_key, ledger["attempts"], finished)
    try:
        sqlcmd_call("finish_step", end, settings)
    except LedgerFailure as e:
        return {**out, "status": "error", "continue": False, "ledger": ledger,
                "messages": [*out.get("messages", []), f"the claim {effect_key} was not ended: {e.message}"]}
    return {**out, "ledger": ledger}


STEPS = {"run-ledger": run_ledger, "write-report-with-ledger": write_report_with_ledger}


def main(argv=None):
    argv = sys.argv if argv is None else argv
    step = STEPS.get(argv[1]) if len(argv) > 1 else None
    if step is None:
        sys.stdout.write(json.dumps(stop("precondition", "the first argument must be one of: " + ", ".join(STEPS))) + "\n")
        return 1
    # mc.main reads the input from the file named in argv[1], or from standard input: only standard input is used here.
    if step is write_report_with_ledger:
        # Only the write reads the token (#648), as write_report.py does on its command line.
        return mc.main(lambda doc, config: write_report_with_ledger(doc, config, token_reader=write_report.runner_token), [argv[0]])
    return mc.main(step, [argv[0]])


if __name__ == "__main__":
    sys.exit(main())
