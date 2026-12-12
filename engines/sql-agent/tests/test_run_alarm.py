"""Tests for run_alarm.py. Run: python engines/sql-agent/tests/test_run_alarm.py

Every case runs one or more checks on a test host (host.py): a folder with the config, the schedules and
the state, a fake sqlcmd that prints what a case tells it to, the real alarm.py or a fake one, and a fixed
clock. A case pins the exact exit code, the exact lines that the job prints, the files that the check
keeps, and the calls that it made. It never matches part of a text.

Then the planted defects: each one is a rule that went wrong in the field or an easy mistake in a runner
like this one, and it names the case that must catch it. The test fails if a case passes with its defect.
"""
import ast
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import host as host_module  # noqa: E402
from host import (  # noqa: E402
    AS_OF, EMPTY, FAKE_ALARM, FAKE_SQLCMD, MORNING, READ_STARTED, REAL_ALARM, STATE, UNCHANGED, Host, good_run, ledger_with, run_alarm,
)

SCRIPT = os.path.join(os.path.dirname(HERE), "run_alarm.py")
# The fake sqlcmd that the cases run. The planted defects of the fake (FAKE_DEFECTS) put a changed copy here.
FAKE_UNDER_TEST = FAKE_SQLCMD
NIGHTLY = {"workflow": "nightly-export", "daily_at": ["01:00"], "utc_offset": "Z", "due_within_seconds": 7200, "enabled": True}
QUOTED = {"workflow": "nightly'export", "daily_at": ["07:00"], "utc_offset": "Z", "due_within_seconds": 7200, "enabled": True}
STATE_AFTER = "2026-01-15T09:10:00.250Z"
MISSED_LINE = "ALARM missed morning-check: the run for 2026-01-15T07:00:00Z did not start. It was due to finish by 2026-01-15T08:00:00Z"
ERROR_50050 = "Msg 50050, Level 16, State 1, Server test-server, Procedure run_ledger_read_runs, Line 12\nThe window is empty, backwards or NULL."
ERROR_50050_SHOWN = "Msg 50050, Level 16, State 1, Server test-server, Procedure run_ledger_read_runs, Line 12 The window is empty, backwards or NULL."
LOGIN_TIMEOUT = "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Login timeout expired."
QUERY_TIMEOUT = "Sqlcmd: Error: Microsoft ODBC Driver 18 for SQL Server : Query timeout expired."
SENT_MISSED = {"sent": [{"code": "missed", "workflow": "morning-check", "scheduled_for": "2026-01-15T07:00:00Z"}]}
FAKE_ALARM_EMPTY = '{"status": "empty", "continue": true, "alarm": false, "alarms": [], "messages": []}'
FAKE_ALARM_ALARM = (
    '{"status": "ok", "continue": false, "alarm": true, "messages": ["x"], '
    '"alarms": [{"code": "missed", "workflow": "morning-check", "scheduled_for": "2026-01-15T07:00:00Z", "message": "x"}]}'
)
REAL = {
    name: getattr(run_alarm, name)
    for name in (
        "read_all", "read_result", "read_workflow", "sqlcmd_command", "run_process", "judged_document", "run_alarm_process",
        "updated_sent", "load_state", "load_schedules", "parse_time", "settle", "append_log", "sql_time", "main", "state_missing_message",
        "last_judged_line", "others_can_write", "files_to_check", "check_files_are_not_writable", "writers_in_sddl", "windows_reason", "posix_reason", "owner_reason",
        "real_path", "parent_folders", "system_tool", "load_config", "trusted_trustee",
    )
}


def check(problems, what, found, expected):
    if found != expected:
        problems.append(f"{what} is {found!r}, expected {expected!r}")


def hours(count):
    return (READ_STARTED + timedelta(hours=count), AS_OF + timedelta(hours=count))


def judged(problems, host, result, code, lines, status, alarms, state, sent, messages=None):
    """The pins that every check has: the exit code, the printed lines, last-output.json, and the state and sent files."""
    check(problems, "exit code", result.code, code)
    check(problems, "printed lines", result.lines, lines)
    output = host.output()
    check(problems, "status", output and output["status"], status)
    check(problems, "alarms", output and [[a["code"], a["workflow"], a["scheduled_for"]] for a in output["alarms"]], alarms)
    if messages is not None:
        check(problems, "messages", output and output["messages"], messages)
    check(problems, "state", host.state(), STATE if state is UNCHANGED else state)
    check(problems, "sent", host.sent(), sent)


def case_good_read():
    problems = []
    host = Host(ledger={"morning-check": ledger_with([good_run()])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "events", host.events(), ["clock", "sqlcmd", "clock"])
        query = (
            "SET NOCOUNT ON; EXECUTE dbo.run_ledger_read_runs @workflow_name = N'morning-check', "
            "@window_start = '20260114 07:10:00 +00:00', @window_end = '20260115 10:10:00 +00:00', @as_json = 1;"
        )
        args = ["-S", "test-server", "-d", "AgentWorkflowsLab", "-E", "-b", "-x", "-y", "0", "-f", "65001", "-l", "15", "-t", "30", "-Q", query]
        check(problems, "sqlcmd arguments", [call["args"] for call in host.calls()], [args])
        check(
            problems, "input.json", host.read_json("input.json"),
            {
                "check_from": "2026-01-14T08:10:00.000Z", "as_of": "2026-01-15T09:10:02.750Z", "judge_until": "2026-01-15T09:10:00.250Z", "schedules": [MORNING],
                "runs": [good_run()], "read_error": None, "workflow_read_errors": {"morning-check": None},
            },
        )
        check(problems, "alarm.log", host.lines_of("alarm.log"), ["2026-01-15T09:10:02.750Z status=empty alarms=0 new=0 exit=0 check_from=2026-01-14T08:10:00Z read_started=2026-01-15T09:10:00.250Z"])
    finally:
        host.close()
    return problems


def case_empty_read_with_nothing_due():
    problems = []
    host = Host(state="2026-01-15T08:10:00Z")
    try:
        result = host.run()
        messages = ["no scheduled time has its deadline after 2026-01-15T08:10:00Z and by 2026-01-15T09:10:00.250Z, so no time was judged in this period"]
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None, messages)
        check(problems, "runs sent to alarm.py", host.read_json("input.json")["runs"], [])
    finally:
        host.close()
    return problems


def case_empty_read_with_a_due_time():
    problems = []
    host = Host()
    try:
        result = host.run()
        lines = [MISSED_LINE, "run_alarm: status=ok alarms=1 new=1 exit=1"]
        alarms = [["missed", "morning-check", "2026-01-15T07:00:00Z"]]
        judged(problems, host, result, 1, lines, "ok", alarms, STATE_AFTER, alarms)
    finally:
        host.close()
    return problems


def case_one_workflow_failed():
    problems = []
    host = Host(schedules=[MORNING, NIGHTLY], ledger={"nightly-export": {"text": ERROR_50050, "exit": 1}})
    try:
        result = host.run()
        error = f"the call for nightly-export failed: sqlcmd exited with code 1: {ERROR_50050_SHOWN}"
        message = f"nightly-export: the run records could not be read, so no time was judged: {error}"
        lines = [MISSED_LINE, f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=1 new=1 exit=1"]
        alarms = [["missed", "morning-check", "2026-01-15T07:00:00Z"]]
        judged(problems, host, result, 1, lines, "unavailable", alarms, UNCHANGED, alarms)
        check(problems, "workflow_read_errors", host.read_json("input.json")["workflow_read_errors"], {"morning-check": None, "nightly-export": error})
        check(problems, "runs sent to alarm.py", host.read_json("input.json")["runs"], [])
        check(problems, "unread_workflows", host.output()["unread_workflows"], ["nightly-export"])
    finally:
        host.close()
    return problems


def case_no_sqlcmd():
    problems = []
    host = Host(config={"sqlcmd": "sqlcmd-that-is-not-installed"})
    try:
        result = host.run()
        error = "the ledger could not be reached: sqlcmd was not found"
        message = f"the run records could not be read: {error}"
        judged(problems, host, result, 1, [f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=0 new=0 exit=1"], "unavailable", [], UNCHANGED, None, [message])
        check(problems, "read_error", host.read_json("input.json")["read_error"], error)
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_ledger_unreachable():
    problems = []
    host = Host(schedules=[MORNING, NIGHTLY], ledger={"morning-check": {"text": LOGIN_TIMEOUT, "exit": 1}})
    try:
        result = host.run()
        error = f"the ledger could not be reached: sqlcmd exited with code 1: {LOGIN_TIMEOUT}"
        message = f"the run records could not be read: {error}"
        judged(problems, host, result, 1, [f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=0 new=0 exit=1"], "unavailable", [], UNCHANGED, None, [message])
        check(problems, "read_error and the workflow errors", [host.read_json("input.json")[key] for key in ("read_error", "workflow_read_errors")], [error, {}])
        check(problems, "workflows called", [call["workflow"] for call in host.calls()], ["morning-check"])
    finally:
        host.close()
    return problems


def case_query_timeout_is_one_workflow():
    problems = []
    host = Host(schedules=[MORNING, NIGHTLY], ledger={"nightly-export": {"text": QUERY_TIMEOUT, "exit": 1}})
    try:
        result = host.run()
        error = f"the call for nightly-export failed: sqlcmd exited with code 1: {QUERY_TIMEOUT}"
        message = f"nightly-export: the run records could not be read, so no time was judged: {error}"
        lines = [MISSED_LINE, f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=1 new=1 exit=1"]
        alarms = [["missed", "morning-check", "2026-01-15T07:00:00Z"]]
        judged(problems, host, result, 1, lines, "unavailable", alarms, UNCHANGED, alarms)
        check(problems, "workflows called", [call["workflow"] for call in host.calls()], ["morning-check", "nightly-export"])
        check(problems, "read_error", host.read_json("input.json")["read_error"], None)
    finally:
        host.close()
    return problems


def failed_read_case(text, shown, exit_code=0, ledger=None):
    problems = []
    host = Host(ledger={"morning-check": ledger or {"text": text, "exit": exit_code}})
    try:
        result = host.run()
        error = f"the call for morning-check failed: {shown}"
        message = f"morning-check: the run records could not be read, so no time was judged: {error}"
        lines = [f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=0 new=0 exit=1"]
        judged(problems, host, result, 1, lines, "unavailable", [], UNCHANGED, None, [message])
        check(problems, "workflow_read_errors", host.read_json("input.json")["workflow_read_errors"], {"morning-check": error})
        check(problems, "runs sent to alarm.py", host.read_json("input.json")["runs"], [])
    finally:
        host.close()
    return problems


HEADER_REFUSAL = "Sqlcmd: The -h and the -y 0 options are mutually exclusive."
W_REFUSAL = "Sqlcmd: The -W and the -y/-Y options are mutually exclusive."
NOT_MODELED = "Sqlcmd fake: -y with a value other than 0 is not modeled by the fake."
FAKE_QUERY = (
    "SET NOCOUNT ON; EXECUTE dbo.run_ledger_read_runs @workflow_name = N'morning-check', "
    "@window_start = '20260114 07:10:00 +00:00', @window_end = '20260115 10:10:00 +00:00', @as_json = 1;"
)


def fake_host(extra=(), config=None, **keywords):
    """A host whose sqlcmd is the fake under test, with extra arguments in front of the ones that run_alarm.py passes."""
    settings = dict(config or {})
    settings["sqlcmd"] = [sys.executable, FAKE_UNDER_TEST] + list(extra)
    return Host(config=settings, **keywords)


def run_fake(host, arguments, environment=None):
    """(exit code, standard output, standard error) of one call of the fake itself, in an environment with no SQLCMD variable but the given ones."""
    host.scenario()
    full = {name: value for name, value in os.environ.items() if not name.upper().startswith("SQLCMD")}
    full.update(host.environment)
    full.update(environment or {})
    done = subprocess.run(
        [sys.executable, FAKE_UNDER_TEST] + arguments + ["-Q", FAKE_QUERY],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=60, env=full,
    )
    return done.returncode, done.stdout.decode("utf-8").replace("\r\n", "\n"), done.stderr.decode("utf-8").replace("\r\n", "\n")


def case_sqlcmd_refuses_an_option():
    """An option that sqlcmd refuses is a failed read on every run, and its message from standard error is in the step output.
    The case is field-2's finding 1 on PR 125 (#133)."""
    problems = []
    host = fake_host(["-h", "-1"])
    try:
        error = f"the call for morning-check failed: sqlcmd exited with code 1: {HEADER_REFUSAL}"
        message = f"morning-check: the run records could not be read, so no time was judged: {error}"
        lines = [f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=0 new=0 exit=1"]
        for attempt in ("first", "second"):
            result = host.run()
            judged(problems, host, result, 1, lines, "unavailable", [], UNCHANGED, None, [message])
            check(problems, f"{attempt} workflow_read_errors", host.read_json("input.json")["workflow_read_errors"], {"morning-check": error})
    finally:
        host.close()
    return problems


def case_fake_refuses_what_sqlcmd_refuses():
    """The fake itself, called with the options that the ODBC Driver 17 sqlcmd stops on: exit code 1, nothing on standard output, and the exact
    message on standard error. Field-1's finding 1 on PR 125 (#133), with the joined forms of finding 2 and the -W refusal of finding 3."""
    problems = []
    host = Host(ledger={"morning-check": {"text": "a" * 300}})
    try:
        header_calls = [
            ["-y", "0", "-h", "-1"], ["-h", "-1", "-y", "0"], ["-y", "0", "-h", "0"], ["-h", "5", "-y", "0"], ["-h-1", "-y", "0"],
            ["-h", "-1", "-y0"], ["-y0", "-h-1"], ["-b", "-x", "-y", "0", "-f", "65001", "-h", "-1"],
        ]
        for arguments in header_calls:
            check(problems, f"the call {arguments}", run_fake(host, arguments), (1, "", HEADER_REFUSAL + "\n"))
        check(problems, "-y 0 with SQLCMDHEADERS set", run_fake(host, ["-y", "0"], {"SQLCMDHEADERS": "-1"}), (1, "", HEADER_REFUSAL + "\n"))
        for arguments in (["-W", "-y", "0"], ["-y", "0", "-W"], ["-W", "-y0"], ["-y0", "-W"]):
            check(problems, f"the call {arguments}", run_fake(host, arguments), (1, "", W_REFUSAL + "\n"))
        # -W is refused with any -y value, not only 0 (field-1's finding 2 on PR 138, #145).
        for arguments in (["-y", "5", "-W"], ["-W", "-y", "5"], ["-y5", "-W"]):
            check(problems, f"the call {arguments}", run_fake(host, arguments), (1, "", W_REFUSAL + "\n"))
        # What it takes: -W alone, -h alone and -y 0 alone.
        check(problems, "-W alone", run_fake(host, ["-W"])[0::2], (0, ""))
        check(problems, "-h -1 alone", run_fake(host, ["-h", "-1"])[0::2], (0, ""))
        check(problems, "-y 0 alone", run_fake(host, ["-y", "0"])[0::2], (0, ""))
        check(problems, "SQLCMDHEADERS set and no -y 0", run_fake(host, [], {"SQLCMDHEADERS": "-1"})[0::2], (0, ""))
    finally:
        host.close()
    return problems


def case_fake_header_and_cut_follow_the_options():
    """What the real sqlcmd prints for a value of 300 characters (runs of 17.11 and 18.7): with neither -y 0 nor -h -1 a header line and the first
    256 characters, with -h -1 alone the first 256 characters and no header line, with -y 0 all 300 characters and no header line."""
    problems = []
    host = Host(ledger={"morning-check": {"text": "a" * 300}})
    try:
        whole = (0, "a" * 300 + "\n", "")
        cut = (0, "a" * 256 + "\n", "")
        headed = (0, "result\n------\n" + "a" * 256 + "\n", "")
        check(problems, "neither option", run_fake(host, ["-b", "-x"]), headed)
        check(problems, "-y 0", run_fake(host, ["-y", "0"]), whole)
        check(problems, "-y0", run_fake(host, ["-y0"]), whole)
        check(problems, "-h -1", run_fake(host, ["-h", "-1"]), cut)
        check(problems, "-h-1", run_fake(host, ["-h-1"]), cut)
    finally:
        host.close()
    return problems


def case_fake_refuses_a_y_value_it_does_not_model():
    """sqlcmd 18.7 sets the width of the header line, the dash line and the value to N for -y N. The fake does not model that, so it refuses a -y
    value other than 0 without -W (exit code 2, nothing on standard output) and a step that passes one fails its test. Finding 1 of field-1's
    review of PR 149 (#145)."""
    problems = []
    host = Host(ledger={"morning-check": {"text": "a" * 300}})
    try:
        for arguments in (["-y", "5"], ["-y5"], ["-y", "8000"], ["-b", "-x", "-y", "300", "-f", "65001"], ["-y", "5", "-h", "-1"], ["-h", "-1", "-y5"]):
            check(problems, f"the call {arguments}", run_fake(host, arguments), (2, "", NOT_MODELED + "\n"))
        # What it takes: -y 0, and no -y at all.
        check(problems, "-y 0", run_fake(host, ["-y", "0"])[0::2], (0, ""))
        check(problems, "no -y", run_fake(host, ["-b", "-x"])[0::2], (0, ""))
        # -W is refused first, with its own message.
        check(problems, "-y 5 -W", run_fake(host, ["-y", "5", "-W"]), (1, "", W_REFUSAL + "\n"))
    finally:
        host.close()
    return problems


def case_sqlcmd_does_not_see_its_variables():
    """A host or job account that sets SQLCMDHEADERS (which makes sqlcmd refuse every -y 0 call) or another SQLCMD variable does not change a read:
    sqlcmd gets no variable that starts with SQLCMD, and with a SQL login it gets SQLCMDPASSWORD. Finding 5 of field-1's review of PR 125 (#133)."""
    problems = []
    variables = {"SQLCMDHEADERS": "-1", "SQLCMDINI": "setup.sql", "SQLCMDCOLSEP": "|", "SQLCMDMAXVARTYPEWIDTH": "0"}
    host = fake_host(ledger={"morning-check": ledger_with([good_run()])})
    host.environment.update(variables)
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "SQLCMD variables that sqlcmd saw with Windows authentication", [call["sqlcmd_variables"] for call in host.calls()], [[]])
    finally:
        host.close()
    host = fake_host(config={"sql_login": "reader_login"}, ledger={"morning-check": ledger_with([good_run()])})
    host.environment.update(variables)
    host.environment["SQLCMDPASSWORD"] = SECRET
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "SQLCMD variables that sqlcmd saw with a SQL login", [call["sqlcmd_variables"] for call in host.calls()], [["SQLCMDPASSWORD"]])
        check(problems, "sqlcmd saw the password variable", [call["password_seen"] for call in host.calls()], [True])
    finally:
        host.close()
    return problems


def case_sqlcmd_environment_is_chosen_by_name():
    """The environment of a sqlcmd call, from a given environment: every name that starts with SQLCMD is out, in any case, and no other name is."""
    problems = []
    given = {
        "PATH": "/usr/bin", "SYSTEMROOT": "C:/Windows", "SQLCMDHEADERS": "-1", "sqlcmdini": "setup.sql", "SqlCmdColSep": "|", "SQLCMD": "1",
        "SQLCMDPASSWORD": SECRET, "SQLCMDERRORLEVEL": "17", "MYSQLCMD": "2", "NOT_SQLCMDUSER": "3",
    }
    kept = {"PATH": "/usr/bin", "SYSTEMROOT": "C:/Windows", "MYSQLCMD": "2", "NOT_SQLCMDUSER": "3"}
    check(problems, "environment with Windows authentication", run_alarm.sqlcmd_environment({"sql_login": None}, dict(given)), kept)
    check(problems, "environment with a SQL login", run_alarm.sqlcmd_environment({"sql_login": "reader_login"}, dict(given)), dict(kept, SQLCMDPASSWORD=SECRET))
    return problems


def case_alarm_py_keeps_the_environment_of_the_step():
    """The alarm.py call gets the environment of the step as it is, SQLCMD variables included: only the sqlcmd call is cleaned (#133). The fake
    alarm.py writes the names of the SQLCMD variables that it was started with. Field-1's finding 1 on PR 138 (#145)."""
    problems = []
    variables = {"SQLCMDHEADERS": "-1", "SQLCMDINI": "setup.sql", "SqlCmdColSep": "|"}
    host = Host(alarm={"stdout": FAKE_ALARM_EMPTY})
    host.environment.update(variables)
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "SQLCMD variables that sqlcmd saw", [call["sqlcmd_variables"] for call in host.calls()], [[]])
        check(problems, "SQLCMD variables that alarm.py saw", host.read_json("alarm-environment.json"), ["SQLCMDCOLSEP", "SQLCMDHEADERS", "SQLCMDINI"])
    finally:
        host.close()
    return problems


def case_host_drops_the_sqlcmd_variables_of_the_test_process():
    """A person who runs the tests with SQLCMD variables in the shell (SQLCMDSERVER, SQLCMDUSER) gets the same result as anyone: neither sqlcmd
    nor alarm.py sees them. Finding 2 of field-1's review of PR 149 (#145)."""
    problems = []
    host = Host(alarm={"stdout": FAKE_ALARM_EMPTY})
    try:
        with mock.patch.dict(os.environ, {"SQLCMDSERVER": "other-server", "sqlcmdUser": "other-login"}):
            result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "SQLCMD variables that sqlcmd saw", [call["sqlcmd_variables"] for call in host.calls()], [[]])
        check(problems, "SQLCMD variables that alarm.py saw", host.read_json("alarm-environment.json"), [])
    finally:
        host.close()
    return problems


def case_cut_json():
    cut = json.dumps({"status": "ok", "runs": [good_run()]})[:100]
    return failed_read_case(cut, f"the result is not one JSON object: {cut}")


def case_not_a_json_object():
    return failed_read_case("[1, 2]", "the result is not one JSON object: [1, 2]")


def case_unknown_status():
    return failed_read_case(None, "the result has status 'error' and runs []", ledger={"result": {"status": "error", "runs": []}})


def case_empty_with_runs():
    return failed_read_case(None, "the result has status 'empty' and runs [1]", ledger={"result": {"status": "empty", "runs": [1]}})


def case_sqlcmd_timeout():
    problems = []
    config = {"sqlcmd_login_seconds": 1, "sqlcmd_query_seconds": 1, "sqlcmd_grace_seconds": 1}
    host = Host(config=config, ledger={"morning-check": {"result": {"status": "empty", "runs": []}, "sleep": 8}})
    try:
        result = host.run()
        error = "the call for morning-check failed: sqlcmd did not finish in 3 seconds"
        message = f"morning-check: the run records could not be read, so no time was judged: {error}"
        lines = [f"PROBLEM unavailable: {message}", "run_alarm: status=unavailable alarms=0 new=0 exit=1"]
        judged(problems, host, result, 1, lines, "unavailable", [], UNCHANGED, None, [message])
    finally:
        host.close()
    return problems


def subprocess_that_times_from_the_start(marker):
    """The subprocess module as run_alarm.py sees it, with run() that starts the time limit only when the file marker exists (or the process
    has ended). A limit of a second that starts at the call is spent by the start of the interpreter on a loaded machine, so the process
    would be killed before it copied its input, and the case would fail for that and not for the limit (#145, finding 4 of field-1's review of PR 149)."""
    def run(command, stdin=None, capture_output=False, timeout=None, env=None):
        with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as process:
            while not os.path.exists(marker) and process.poll() is None:
                time.sleep(0.02)
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    return types.SimpleNamespace(**dict(vars(subprocess), run=run))


def alarm_failure_case(alarm, message, limit=30, timed_from_the_start=False):
    problems = []
    host = Host(alarm=alarm, config={"alarm_timeout_seconds": limit})
    try:
        patches = [("subprocess", subprocess_that_times_from_the_start(host.where("alarm-environment.json")))] if timed_from_the_start else ()
        result = host.run(patches=patches)
        lines = [f"PROBLEM error: {message}", "run_alarm: status=error alarms=0 new=0 exit=1"]
        judged(problems, host, result, 1, lines, "error", [], UNCHANGED, None, [message])
        check(problems, "the input alarm.py read", host.read("alarm-saw.json"), host.read("input.json"))
    finally:
        host.close()
    return problems


def case_alarm_exit_code_does_not_match():
    return alarm_failure_case({"stdout": FAKE_ALARM_EMPTY, "exit": 3}, "alarm.py exit code 3 does not match continue True")


def case_alarm_exit_0_with_an_alarm():
    return alarm_failure_case({"stdout": FAKE_ALARM_ALARM, "exit": 0}, "alarm.py exit code 0 does not match continue False")


def case_alarm_crash():
    alarm = {"stderr": "Traceback (most recent call last): planted crash", "exit": 1}
    return alarm_failure_case(alarm, "alarm.py exit code 1 and it wrote no output: Traceback (most recent call last): planted crash")


def case_alarm_text_output():
    return alarm_failure_case({"stdout": "not json at all", "exit": 0}, "alarm.py exit code 0 and its output is not its output document: not json at all")


def case_alarm_timeout():
    return alarm_failure_case({"sleep": 8, "stdout": FAKE_ALARM_EMPTY}, "alarm.py was stopped: alarm.py did not finish in 1 seconds", limit=1, timed_from_the_start=True)


def case_state_missing():
    problems = []
    host = Host(state=None)
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "check_from", host.read_json("input.json")["check_from"], "2026-01-15T08:10:00.250Z")
        check(problems, "window_start", [call["start"] for call in host.calls()], ["20260115 07:10:00 +00:00"])
    finally:
        host.close()
    return problems


def case_state_unreadable():
    problems = []
    host = Host(state=None)
    try:
        host.write("state.json", "not json")
        result = host.run()
        message = "the state file state.json is not JSON: Expecting value: line 1 column 1 (char 0)"
        lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "status and messages", [host.output()["status"], host.output()["messages"]], ["precondition", [message]])
        check(problems, "state.json", host.read("state.json"), "not json")
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_state_without_an_offset():
    problems = []
    host = Host(state="2026-01-14T08:10:00")
    try:
        result = host.run()
        message = "check_from in the state file is not an ISO 8601 time with a UTC offset: '2026-01-14T08:10:00'"
        lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), "2026-01-14T08:10:00")
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_sent_file_unreadable():
    problems = []
    host = Host()
    try:
        host.write("sent.json", "[1]")
        result = host.run()
        message = "the sent file sent.json does not hold a list named sent"
        lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state and sent file", [host.state(), host.read("sent.json")], [STATE, "[1]"])
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


SECRET = "test-secret-value-1234"
PASSWORD_NAME = "SQLCMDPASSWORD"


def files_holding(host, text):
    """The files in the host folder that hold text, as bytes in any file."""
    found = []
    for name in sorted(os.listdir(host.path)):
        path = host.where(name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                if text.encode("utf-8") in handle.read():
                    found.append(name)
    return found


def case_sql_login_is_not_windows_authentication():
    problems = []
    host = Host(config={"sql_login": "reader_login"}, ledger={"morning-check": ledger_with([good_run()])})
    host.environment["SQLCMDPASSWORD"] = SECRET
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        arguments = [call["args"][:-1] for call in host.calls()]
        expected = ["-S", "test-server", "-d", "AgentWorkflowsLab", "-U", "reader_login", "-b", "-x", "-y", "0", "-f", "65001", "-l", "15", "-t", "30", "-Q"]
        check(problems, "sqlcmd arguments", arguments, [expected])
        # Finding 4 of the review of #38: the password reaches sqlcmd only through its environment.
        check(problems, "sqlcmd saw the password variable", [call["password_seen"] for call in host.calls()], [True])
        check(problems, "printed lines holding the password", [line for line in result.lines if SECRET in line], [])
        check(problems, "files holding the password", files_holding(host, SECRET), [])
    finally:
        host.close()
    return problems


def case_settings_are_used():
    """database comes from the config. (From the review of #38: no case set it.)"""
    problems = []
    host = Host(config={"database": "AgentWorkflowsLabCopy"}, ledger={"morning-check": ledger_with([good_run()])})
    try:
        result = host.run()
        check(problems, "exit code", result.code, 0)
        check(problems, "database", [call["args"][call["args"].index("-d") + 1] for call in host.calls()], ["AgentWorkflowsLabCopy"])
    finally:
        host.close()
    return problems


def case_sql_login_without_a_password():
    problems = []
    for value in (None, ""):
        host = Host(config={"sql_login": "reader_login"})
        if value is not None:
            host.environment["SQLCMDPASSWORD"] = value
        try:
            result = host.run()
            message = "sql_login is set and the environment variable SQLCMDPASSWORD is missing or empty, so sqlcmd would stop to ask for a password"
            lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
            check(problems, f"exit code and lines with {value!r}", [result.code, result.lines], [1, lines])
            check(problems, "state", host.state(), STATE)
            check(problems, "calls", host.calls(), [])
        finally:
            host.close()
    return problems


def case_schedules_missing():
    problems = []
    host = Host()
    try:
        os.remove(host.where("schedules.json"))
        # The check of the files names a missing file first (#488, case_a_missing_file_is_named_as_missing), so it is off here, and
        # the reader of the schedules file is the one under test.
        result = host.run(patches=(("check_files_are_not_writable", lambda config, config_path: {}),))
        message = "the schedules file schedules.json does not exist"
        lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), STATE)
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def document_of(result):
    return json.loads("\n".join(result.lines))


def case_config_problems():
    problems = []
    host = Host(config={"server": " ", "sqlcmd_timeout": 5, "alarm_timeout_seconds": 0})
    try:
        result = host.run()
        document = document_of(result)
        expected = [
            "the config has a setting that this script does not know: sqlcmd_timeout",
            "the config has no server",
            "the config setting alarm_timeout_seconds is not a whole number above 0: 0",
        ]
        check(problems, "exit code", result.code, 1)
        check(problems, "status and messages", [document["status"], document["messages"]], ["precondition", expected])
        check(problems, "files written", sorted(name for name in os.listdir(host.path) if name in ("last-output.json", "alarm.log", "input.json")), [])
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_usage():
    problems = []
    host = Host()
    try:
        result = host.run(argv=["run_alarm.py"])
        document = document_of(result)
        check(problems, "exit code", result.code, 1)
        check(problems, "status and messages", [document["status"], document["messages"]], ["precondition", ["usage: python run_alarm.py --config <alarm-host.json>"]])
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_output_not_saved():
    problems = []
    host = Host(ledger={"morning-check": ledger_with([good_run()])})
    try:
        full = OSError(28, "No space left on device", "last-output.json")
        result = host.run(patches=[("save_output", mock.Mock(side_effect=full))])
        lines = ["run_alarm: status=empty alarms=0 new=0 exit=0", "run_alarm: could not save the result: No space left on device: last-output.json"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), STATE)
        check(problems, "alarm.log", host.lines_of("alarm.log"), [])
    finally:
        host.close()
    return problems


def case_repeated_alarm_exits_0():
    problems = []
    host = Host()
    try:
        host.write("sent.json", SENT_MISSED)
        result = host.run()
        lines = [MISSED_LINE.replace("ALARM", "REPEAT", 1), "run_alarm: status=ok alarms=1 new=0 exit=0"]
        judged(problems, host, result, 0, lines, "ok", [["missed", "morning-check", "2026-01-15T07:00:00Z"]], STATE_AFTER, [["missed", "morning-check", "2026-01-15T07:00:00Z"]])
    finally:
        host.close()
    return problems


def case_sent_keys():
    problems = []
    host = Host(schedules=[MORNING, QUOTED], state="2026-01-13T09:10:00Z")
    try:
        host.write("sent.json", {"sent": [{"code": "missed", "workflow": "morning-check", "scheduled_for": "2026-01-14T07:00:00Z"}]})
        result = host.run()
        alarms = [
            ["missed", "morning-check", "2026-01-14T07:00:00Z"],
            ["missed", "morning-check", "2026-01-15T07:00:00Z"],
            ["missed", "nightly'export", "2026-01-14T07:00:00Z"],
            ["missed", "nightly'export", "2026-01-15T07:00:00Z"],
        ]
        lines = [
            "REPEAT missed morning-check: the run for 2026-01-14T07:00:00Z did not start. It was due to finish by 2026-01-14T08:00:00Z",
            "ALARM missed morning-check: the run for 2026-01-15T07:00:00Z did not start. It was due to finish by 2026-01-15T08:00:00Z",
            "ALARM missed nightly'export: the run for 2026-01-14T07:00:00Z did not start. It was due to finish by 2026-01-14T09:00:00Z",
            "ALARM missed nightly'export: the run for 2026-01-15T07:00:00Z did not start. It was due to finish by 2026-01-15T09:00:00Z",
            "run_alarm: status=ok alarms=4 new=3 exit=1",
        ]
        judged(problems, host, result, 1, lines, "ok", alarms, STATE_AFTER, alarms)
        queries = [call["args"][-1] for call in host.calls()]
        expected = [
            f"SET NOCOUNT ON; EXECUTE dbo.run_ledger_read_runs @workflow_name = N'{name}', @window_start = '20260113 07:10:00 +00:00', "
            "@window_end = '20260115 10:10:00 +00:00', @as_json = 1;"
            for name in ("morning-check", "nightly''export")
        ]
        check(problems, "queries", queries, expected)
    finally:
        host.close()
    return problems


def case_runs_of_every_workflow_are_joined():
    problems = []
    nightly = dict(NIGHTLY, daily_at=["07:00"], due_within_seconds=3600)
    morning_run = good_run()
    nightly_run = good_run("nightly-export", key="run-2")
    host = Host(schedules=[MORNING, nightly], ledger={"morning-check": ledger_with([morning_run]), "nightly-export": ledger_with([nightly_run])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "runs sent to alarm.py", host.read_json("input.json")["runs"], [morning_run, nightly_run])
        check(problems, "events", host.events(), ["clock", "sqlcmd", "sqlcmd", "clock"])
        check(problems, "as_of", host.read_json("input.json")["as_of"], "2026-01-15T09:10:02.750Z")
    finally:
        host.close()
    return problems


def case_schedule_off_is_raised_once():
    problems = []
    off = dict(MORNING, enabled=False)
    host = Host(schedules=[off], state="2026-01-15T08:10:00Z")
    try:
        line = "ALARM schedule_off morning-check: the schedule is switched off, so no run is expected. Take it off the list, or set paused_until, if that is meant"
        first = host.run(times=hours(0))
        key = [["schedule_off", "morning-check", None]]
        check(problems, "first check", [first.code, first.lines, host.sent()], [1, [line, "run_alarm: status=ok alarms=1 new=1 exit=1"], key])
        second = host.run(times=hours(1))
        check(problems, "second check", [second.code, second.lines, host.sent()], [0, [line.replace("ALARM", "REPEAT", 1), "run_alarm: status=ok alarms=1 new=0 exit=0"], key])
        host.write("schedules.json", [MORNING])
        third = host.run(times=hours(2))
        check(problems, "check after it is switched on", [third.code, third.lines, host.sent()], [0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], []])
        host.write("schedules.json", [off])
        fourth = host.run(times=hours(3))
        check(problems, "check after it is switched off again", [fourth.code, fourth.lines, host.sent()], [1, [line, "run_alarm: status=ok alarms=1 new=1 exit=1"], key])
        check(problems, "alarm.log lines", len(host.lines_of("alarm.log")), 4)
    finally:
        host.close()
    return problems


def case_sqlcmd_is_found_on_the_path():
    problems = []
    host = Host(config={"sqlcmd": "sqlcmd"}, ledger={"morning-check": ledger_with([good_run()])})
    shims = tempfile.mkdtemp()
    try:
        if os.name == "nt":
            shim = os.path.join(shims, "sqlcmd.cmd")
            with open(shim, "w", encoding="ascii") as handle:
                handle.write(f'@"{sys.executable}" "{FAKE_SQLCMD}" %*\r\n')
        else:
            shim = os.path.join(shims, "sqlcmd")
            with open(shim, "w", encoding="ascii") as handle:
                handle.write(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SQLCMD}" "$@"\n')
            os.chmod(shim, 0o755)
        host.environment["PATH"] = shims + os.pathsep + os.environ.get("PATH", "")
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "calls", [call["workflow"] for call in host.calls()], ["morning-check"])
    finally:
        host.close()
        shutil.rmtree(shims, ignore_errors=True)
    return problems


SENT_OFF = {"sent": [{"code": "schedule_off", "workflow": "morning-check", "scheduled_for": None}]}
LOG_LINE_EMPTY = "2026-01-15T03:10:02.750Z status=empty alarms=0 new=0 exit=0 check_from=2026-01-14T08:10:00Z"
LOG_LINE_PRECONDITION = "2026-01-15T03:10:02.750Z status=precondition alarms=0 new=0 exit=1 check_from=None"
LOG_LINE_WITH_START = "2026-01-15T05:10:02.750Z status=ok alarms=1 new=1 exit=1 check_from=2026-01-14T10:10:00.000Z read_started=2026-01-15T05:10:00.250Z"
STATE_MISSING_REASON = (
    "the state file state.json does not exist, but alarm.log shows an earlier check that judged a period, "
    "and the values are those of its last ok or empty line"
)
STATE_MISSING_MESSAGE = f"write check_from in state.json by hand (check_from=2026-01-14T08:10:00Z is safe): {STATE_MISSING_REASON}"
STATE_MISSING_MESSAGE_WITH_START = (
    "write check_from in state.json by hand (check_from=2026-01-14T10:10:00.000Z is safe, "
    f"read_started=2026-01-15T05:10:00.250Z is exact): {STATE_MISSING_REASON}"
)


def case_alarm_empty_that_says_stop():
    stdout = '{"status": "empty", "continue": false, "alarm": true, "alarms": [], "messages": []}'
    return alarm_failure_case({"stdout": stdout, "exit": 1}, "alarm.py status 'empty' does not match continue False")


def case_alarm_ok_that_lists_no_alarm():
    stdout = '{"status": "ok", "continue": false, "alarm": true, "alarms": [], "messages": []}'
    return alarm_failure_case({"stdout": stdout, "exit": 1}, "alarm.py status 'ok' lists no alarm")


def case_schedule_off_after_an_unavailable_check():
    problems = []
    night = dict(NIGHTLY, daily_at=["07:00"], due_within_seconds=3600)
    off = dict(MORNING, enabled=False)
    ledger = {"nightly-export": ledger_with([good_run("nightly-export", key="run-2")])}
    host = Host(schedules=[off, night], state="2026-01-15T07:30:00Z", ledger=ledger)
    try:
        line = "ALARM schedule_off morning-check: the schedule is switched off, so no run is expected. Take it off the list, or set paused_until, if that is meant"
        key = [["schedule_off", "morning-check", None]]
        first = host.run(times=hours(0))
        check(problems, "first check", [first.code, first.lines, host.sent()], [1, [line, "run_alarm: status=ok alarms=1 new=1 exit=1"], key])
        # The schedule is on again and another workflow cannot be read.
        host.schedules = [MORNING, night]
        host.write("schedules.json", host.schedules)
        host.ledger = {"nightly-export": {"text": ERROR_50050, "exit": 1}}
        second = host.run(times=hours(1))
        check(problems, "second check", [second.code, host.output()["status"], host.sent()], [1, "unavailable", []])
        host.schedules = [off, night]
        host.write("schedules.json", host.schedules)
        host.ledger = ledger
        third = host.run(times=hours(2))
        check(problems, "third check, switched off again", [third.code, third.lines, host.sent()], [1, [line, "run_alarm: status=ok alarms=1 new=1 exit=1"], key])
    finally:
        host.close()
    return problems


def case_state_missing_after_an_earlier_check():
    problems = []
    host = Host(state=None)
    try:
        host.write("alarm.log", LOG_LINE_EMPTY + "\n")
        result = host.run()
        lines = [f"PROBLEM precondition: {STATE_MISSING_MESSAGE}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), None)
        check(problems, "calls", host.calls(), [])
        check(problems, "alarm.log", host.lines_of("alarm.log")[0], LOG_LINE_EMPTY)
    finally:
        host.close()
    return problems


def case_state_missing_names_read_started():
    problems = []
    host = Host(state=None)
    try:
        # The last judged line wins over an older one, and a failed check after it is not an earlier check.
        host.write("alarm.log", "\n".join([LOG_LINE_EMPTY, LOG_LINE_WITH_START, LOG_LINE_PRECONDITION]) + "\n")
        result = host.run()
        lines = [f"PROBLEM precondition: {STATE_MISSING_MESSAGE_WITH_START}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), None)
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_state_missing_message_keeps_its_values_with_a_long_log_name():
    problems = []
    host = Host(state=None, config={"log": "missed-run-alarm.log"})
    try:
        host.write("missed-run-alarm.log", LOG_LINE_WITH_START + "\n")
        result = host.run()
        line = result.lines[0]
        reason_at = line.find("the state file")
        # Both values must come before the reason, so a longer file name cuts only the reason (#54).
        values_at = [line.find("2026-01-14T10:10:00.000Z"), line.find("2026-01-15T05:10:00.250Z")]
        check(problems, "both values come before the reason", [reason_at > 0, [0 <= at < reason_at for at in values_at]], [True, [True, True]])
    finally:
        host.close()
    return problems


def case_state_missing_message_keeps_its_values_with_long_names():
    """With longer names for both files the 300-character cut removes only the reason, never a value (#54)."""
    problems = []
    host = Host(state=None, config={"log": "missed-run-alarm-history.log", "state": "missed-run-alarm-state.json"})
    try:
        host.write("missed-run-alarm-history.log", LOG_LINE_WITH_START + "\n")
        result = host.run()
        message = (
            "write check_from in missed-run-alarm-state.json by hand (check_from=2026-01-14T10:10:00.000Z is safe, "
            "read_started=2026-01-15T05:10:00.250Z is exact): the state file missed-run-alarm-state.json does not exist, "
            "but missed-run-alarm-history.log shows an earlier check that judged a period, and the v..."
        )
        lines = [f"PROBLEM precondition: {message}", "run_alarm: status=precondition alarms=0 new=0 exit=1"]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
    finally:
        host.close()
    return problems


def case_log_unreadable():
    problems = []
    host = Host(state=None)
    try:
        # A folder in the place of alarm.log: it exists and cannot be read, as a file that another account holds open would be.
        os.mkdir(host.where("alarm.log"))
        try:
            open(host.where("alarm.log"), encoding="utf-8")
        except OSError as error:
            reason = error.strerror
        result = host.run()
        lines = [
            f"PROBLEM precondition: the log alarm.log cannot be read: {reason}",
            "run_alarm: status=precondition alarms=0 new=0 exit=1",
            f"run_alarm: could not save the result: {reason}: {host.where('alarm.log')}",
        ]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "status and messages", [host.output()["status"], host.output()["messages"]], ["precondition", [f"the log alarm.log cannot be read: {reason}"]])
        check(problems, "state", host.state(), None)
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_state_missing_after_a_failed_first_check():
    problems = []
    host = Host(state=None)
    try:
        host.write("alarm.log", LOG_LINE_PRECONDITION + "\n")
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "check_from", (host.read_json("input.json") or {}).get("check_from"), "2026-01-15T08:10:00.250Z")
    finally:
        host.close()
    return problems


def case_first_lookback_setting():
    problems = []
    host = Host(state=None, config={"first_lookback_seconds": 7200}, ledger={"morning-check": ledger_with([good_run()])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "check_from", host.read_json("input.json")["check_from"], "2026-01-15T07:10:00.250Z")
    finally:
        host.close()
    return problems


def case_schedule_off_is_kept_when_the_ledger_is_unreachable():
    problems = []
    night = dict(NIGHTLY, daily_at=["07:00"], due_within_seconds=3600)
    off = dict(MORNING, enabled=False)
    good = {"nightly-export": ledger_with([good_run("nightly-export", key="run-2")])}
    host = Host(schedules=[off, night], state="2026-01-15T07:30:00Z", ledger=good)
    try:
        line = "ALARM schedule_off morning-check: the schedule is switched off, so no run is expected. Take it off the list, or set paused_until, if that is meant"
        key = [["schedule_off", "morning-check", None]]
        first = host.run(times=hours(0))
        check(problems, "first check", [first.code, first.lines, host.sent()], [1, [line, "run_alarm: status=ok alarms=1 new=1 exit=1"], key])
        # The login to the ledger times out on the first call, so alarm.py judges no schedule and lists no alarm.
        host.ledger = {"morning-check": {"text": LOGIN_TIMEOUT, "exit": 1}}
        second = host.run(times=hours(1))
        check(problems, "second check", [second.code, host.output()["status"], host.output()["unread_workflows"], host.sent()], [1, "unavailable", [], key])
        host.ledger = good
        third = host.run(times=hours(2))
        repeat = line.replace("ALARM", "REPEAT", 1)
        check(problems, "third check, still switched off", [third.code, third.lines, host.sent()], [0, [repeat, "run_alarm: status=ok alarms=1 new=0 exit=0"], key])
    finally:
        host.close()
    return problems


def case_state_with_an_offset():
    problems = []
    host = Host(state="2026-01-14T09:10:00+01:00", ledger={"morning-check": ledger_with([good_run()])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "check_from", host.read_json("input.json")["check_from"], "2026-01-14T08:10:00.000Z")
        check(problems, "window_start", [call["start"] for call in host.calls()], ["20260114 07:10:00 +00:00"])
    finally:
        host.close()
    return problems


def failed_save_case(target, name):
    problems = []
    host = Host()
    try:
        result = host.run(patches=[(target, mock.Mock(side_effect=OSError(28, "No space left on device", name)))])
        lines = [
            MISSED_LINE, "run_alarm: status=ok alarms=1 new=1 exit=1",
            f"run_alarm: could not save the result: No space left on device: {name}",
        ]
        check(problems, "exit code and lines", [result.code, result.lines], [1, lines])
        check(problems, "state", host.state(), STATE)
        check(problems, "sent", host.sent(), None)
    finally:
        host.close()
    return problems


def case_sent_not_saved():
    return failed_save_case("save_sent", "sent.json")


def case_log_not_saved():
    return failed_save_case("append_log", "alarm.log")


def case_ok_without_runs():
    return failed_read_case(None, "the result has status 'ok' and runs None", ledger={"result": {"status": "ok"}})


def case_schedule_off_is_kept_when_alarm_py_crashes():
    problems = []
    host = Host(alarm={"stderr": "Traceback (most recent call last): planted crash", "exit": 1})
    try:
        host.write("sent.json", SENT_OFF)
        before = host.read("sent.json")
        result = host.run()
        check(problems, "exit code", result.code, 1)
        check(problems, "status", host.output()["status"], "error")
        check(problems, "sent file", host.read("sent.json"), before)
    finally:
        host.close()
    return problems


def case_crash_after_the_read():
    problems = []
    host = Host()
    try:
        result = host.run(patches=[("take_as_of", mock.Mock(side_effect=RuntimeError("planted")))])
        check(problems, "exit code and lines", [result.code, result.lines], [1, ["run_alarm: the check crashed: RuntimeError: planted"]])
        check(problems, "state", host.state(), STATE)
    finally:
        host.close()
    return problems


def case_workflow_name_outside_ascii():
    problems = []
    cafe = dict(MORNING, workflow="café-report")
    host = Host(schedules=[cafe], ledger={"café-report": ledger_with([good_run("café-report")])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None)
        check(problems, "workflow of the run sent to alarm.py", [run["workflow"] for run in host.read_json("input.json")["runs"]], ["café-report"])
    finally:
        host.close()
    return problems


def run_script(host, *extra):
    """Run run_alarm.py as a process with the real clock. Return its exit code. A host with real_acl runs its own copy."""
    host.scenario()
    environment = dict(os.environ, **host.environment)
    script = host.where("run_alarm.py") if host.real_acl else SCRIPT
    command = [sys.executable, "-I", "-B", script, "--config", host.where("alarm-host.json"), *extra]
    return subprocess.run(command, capture_output=True, env=environment, timeout=60).returncode


def now_text(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds").replace("+00:00", "Z")


def case_process_exit_codes():
    problems = []
    quiet = dict(MORNING, active_from="2099-01-01T00:00:00Z")
    host = Host(schedules=[quiet], state=now_text(), real_acl=True)
    try:
        check(problems, "exit code of a check that found nothing", run_script(host), 0)
        check(problems, "last status", host.output()["status"], "empty")
    finally:
        host.close()
    host = Host(state=now_text(timedelta(days=-2)), real_acl=True)
    try:
        check(problems, "exit code of a check that found a missed run", run_script(host), 1)
        check(problems, "last status", host.output()["status"], "ok")
    finally:
        host.close()
    check(problems, "exit code with no arguments", subprocess.run([sys.executable, "-I", "-B", SCRIPT], capture_output=True).returncode, 1)
    return problems


# The files and folders of the job must not be writable by others (#488).
GOOD_NOTHING_DUE = ["no scheduled time has its deadline after 2026-01-15T08:10:00Z and by 2026-01-15T09:10:00.250Z, so no time was judged in this period"]
REFUSAL_LAST = "only the account that runs the job and administrators may change these files and folders: see the README, Install step 2 (icacls on Windows, chown and chmod on Linux)"
JOB_SID = "S-1-5-21-1-2-3-1001"
# What icacls /save writes for a folder made under a drive root with the defaults of Windows: Users and Authenticated Users can change it.
DEFAULT_FOLDER_SDDL = "D:AI(A;OICIID;FA;;;BA)(A;OICIID;FA;;;SY)(A;OICIID;0x1200a9;;;BU)(A;ID;0x1301bf;;;AU)(A;OICIIOID;SDGXGWGR;;;AU)"
# The same defaults as icacls writes them for a folder that inherits the drive root: Users hold add file and add subfolder as DC and LC.
LC_DC_FOLDER_SDDL = "D:AI(A;OICIID;FA;;;BA)(A;OICIID;FA;;;SY)(A;CIID;LC;;;BU)(A;CIID;DC;;;BU)"
HARD_FOLDER_SDDL = f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;{JOB_SID})"
MODIFY_FOLDER_SDDL = f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1301bf;;;{JOB_SID})"
INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
# A SID that only begins with the one of the update installer: another account, with one more sub-authority.
INSTALLER_LOOKALIKE = INSTALLER + "-1-2"


def case_a_good_install_is_run():
    problems = []
    host = Host(state="2026-01-15T08:10:00Z", real_acl=True)
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None, GOOD_NOTHING_DUE)
        check(problems, "calls made", len(host.calls()), 1)
    finally:
        host.close()
    return problems


def refusal_problems(host, expected):
    """Run one check on a host with real_acl. It must print one precondition document with exactly these messages, and do nothing else."""
    problems = []
    result = host.run()
    check(problems, "exit code", result.code, 1)
    try:
        document = document_of(result)
        check(problems, "status and messages", [document["status"], document["messages"]], ["precondition", expected])
    except ValueError:
        # A check that did not refuse prints its one status line, which is not a document.
        problems.append(f"no precondition document, the output was {result.lines}")
    check(problems, "calls", host.calls(), [])
    check(problems, "state", host.state(), STATE)
    check(problems, "files written", sorted(name for name in os.listdir(host.path) if name in ("last-output.json", "alarm.log", "input.json", "sent.json")), [])
    return problems


def make_writable(target, mode):
    """Let others change target. On Windows that is a grant to Everyone, whatever the mode, which icacls /save writes as WD."""
    if os.name == "nt":
        subprocess.run([host_module.windows_tool("icacls.exe"), target, "/grant", "*S-1-1-0:(M)"], capture_output=True, check=True)
    else:
        os.chmod(target, mode)


def case_a_file_that_others_can_write_is_refused():
    problems = []
    group, world, both = "its group or an ACL entry can write it", "every account can write it", "its group or an ACL entry can write it, and every account can write it"
    everyone = "it can be changed by WD"
    # The file or folder, its mode, the line that names it, and the reason on a system with modes. The folder line comes as the first file is looked at.
    refusals = [
        ("run_alarm.py", 0o664, "run_alarm.py", group),
        ("alarm-host.json", 0o646, "the config", world),
        ("alarm.py", 0o666, "alarm.py", both),
        ("schedules.json", 0o664, "the schedules file", group),
        ("", 0o775, "the folder", group),
        ("", 0o757, "the folder", world),
    ]
    if os.name == "nt":
        refusals = [(name, mode, label, everyone) for name, mode, label, reason in refusals[:5]]
    for name, mode, label, reason in refusals:
        host = Host(state=STATE, real_acl=True)
        try:
            target = host.where(name) if name else host.path
            make_writable(target, mode)
            line = f"refusing to run, {label}: {reason}: {target}"
            problems += [f"{name or 'folder'} {oct(mode)}: {item}" for item in refusal_problems(host, [line, REFUSAL_LAST])]
        finally:
            host.close()
    return problems


def case_every_file_that_others_can_write_is_named():
    problems = []
    host = Host(state=STATE, real_acl=True)
    try:
        make_writable(host.path, 0o775)
        make_writable(host.where("alarm.py"), 0o666)
        make_writable(host.where("schedules.json"), 0o646)
        if os.name == "nt":
            reasons = ["it can be changed by WD"] * 3
        else:
            reasons = ["its group or an ACL entry can write it", "its group or an ACL entry can write it, and every account can write it", "every account can write it"]
        expected = [
            f"refusing to run, the folder: {reasons[0]}: {host.path}",
            f"refusing to run, alarm.py: {reasons[1]}: {host.where('alarm.py')}",
            f"refusing to run, the schedules file: {reasons[2]}: {host.where('schedules.json')}",
            REFUSAL_LAST,
        ]
        problems += refusal_problems(host, expected)
    finally:
        host.close()
    return problems


def case_a_file_owned_by_another_account_is_refused():
    if os.name == "nt":
        return []
    problems = []
    def stat_of(mode, owner):
        return types.SimpleNamespace(st_mode=mode, st_uid=owner)
    for what, mode, owner, expected in (
        ("owned by another account", 0o100644, 4242, "another account owns it"),
        ("owned by another account and group-writable", 0o100664, 4242, "its group or an ACL entry can write it, and another account owns it"),
        ("owned by root", 0o100644, 0, None),
        ("owned by this account", 0o100644, 1000, None),
    ):
        with mock.patch.object(run_alarm.os, "stat", lambda path, info=stat_of(mode, owner): info), mock.patch.object(run_alarm.os, "geteuid", lambda: 1000):
            check(problems, what, run_alarm.posix_reason("somewhere"), expected)
    return problems


def mode_of(mode, owner):
    return types.SimpleNamespace(st_mode=mode, st_uid=owner)


def case_a_parent_folder_may_be_shared_only_with_the_sticky_bit():
    """A folder above the install may be open to every account when it has the sticky bit and root or the job's account owns it, as
    /tmp is (#488). The modes are given to the check, so the case runs on every system."""
    problems = []
    folder = 0o040000
    both = "its group or an ACL entry can write it, and every account can write it"
    for what, mode, owner, parent, expected in (
        ("a 1777 parent owned by root", folder | 0o1777, 0, True, None),
        ("a 1777 parent owned by this account", folder | 0o1777, 1000, True, None),
        ("a 1777 parent owned by another account", folder | 0o1777, 4242, True, both + ", and another account owns it"),
        ("a 0777 parent with no sticky bit", folder | 0o777, 0, True, both),
        ("a 0775 parent with no sticky bit", folder | 0o775, 1000, True, "its group or an ACL entry can write it"),
        ("a 0755 parent owned by root", folder | 0o755, 0, True, None),
        ("a 0755 parent owned by another account", folder | 0o755, 4242, True, "another account owns it"),
        ("a 1777 folder of the files", folder | 0o1777, 0, False, both),
    ):
        with mock.patch.object(run_alarm.os, "stat", lambda path, info=mode_of(mode, owner): info), mock.patch.object(run_alarm.os, "geteuid", lambda: 1000, create=True):
            check(problems, what, run_alarm.posix_reason("somewhere", parent), expected)
    return problems


def case_rights_that_cannot_be_read_on_a_system_with_modes_are_refused():
    problems = []

    def refuse(path):
        raise PermissionError(13, "Permission denied")

    with mock.patch.object(run_alarm.os, "stat", refuse):
        check(problems, "a file whose mode cannot be read", run_alarm.posix_reason("somewhere"), "its rights could not be read: Permission denied")
    return problems


def open_folder(mode=0o777):
    """A new folder that the mode lets others write, by its real path."""
    folder = os.path.realpath(tempfile.mkdtemp())
    os.chmod(folder, mode)
    return folder


def case_a_file_reached_through_a_link_is_read_where_it_really_is():
    """Only a system with modes makes a link without a privilege, so the case runs there."""
    if os.name == "nt":
        return []
    problems = []
    for name in ("alarm.py", "run_alarm.py"):
        host = Host(state=STATE, real_acl=True)
        other = open_folder()
        try:
            real = os.path.join(other, name)
            shutil.copyfile(host.where(name), real)
            os.chmod(real, 0o644)
            os.remove(host.where(name))
            os.symlink(real, host.where(name))
            expected = [f"refusing to run, the folder: its group or an ACL entry can write it, and every account can write it: {other}", REFUSAL_LAST]
            problems += [f"{name} behind a link: {item}" for item in refusal_problems(host, expected)]
        finally:
            host.close()
            shutil.rmtree(other)
    return problems


def case_an_install_under_a_folder_that_others_can_write_is_refused():
    if os.name == "nt":
        return []
    problems = []
    for what, through_a_link in (("the install is in the folder", False), ("the install folder is a link to a folder in it", True)):
        outer = open_folder()
        home = open_folder(0o755)
        host = Host(state=STATE, real_acl=True, folder=outer)
        try:
            if through_a_link:
                link = os.path.join(home, "install")
                os.symlink(host.path, link)
                host.path = link
            expected = [f"refusing to run, a parent folder: its group or an ACL entry can write it, and every account can write it: {outer}", REFUSAL_LAST]
            problems += [f"{what}: {item}" for item in refusal_problems(host, expected)]
        finally:
            host.close()
            shutil.rmtree(outer)
            shutil.rmtree(home)
    return problems


def case_an_install_under_a_sticky_folder_is_run():
    if os.name == "nt":
        return []
    problems = []
    outer = open_folder(0o1777)
    host = Host(state="2026-01-15T08:10:00Z", real_acl=True, folder=outer)
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None, GOOD_NOTHING_DUE)
    finally:
        host.close()
        shutil.rmtree(outer)
    return problems


def case_a_schedules_file_in_another_folder_is_checked_where_it_is():
    problems = []
    reason = "it can be changed by WD" if os.name == "nt" else "its group or an ACL entry can write it, and every account can write it"
    for what, open_it in (("a folder that only the job's account can write", False), ("a folder that every account can write", True)):
        other = open_folder(0o755)
        host = Host(state=STATE if open_it else "2026-01-15T08:10:00Z", real_acl=True, config={"schedules": os.path.join(other, "schedules.json")})
        try:
            shutil.copyfile(host.where("schedules.json"), os.path.join(other, "schedules.json"))
            host.lock_down(other)
            if open_it:
                make_writable(other, 0o777)
                problems += [f"{what}: {item}" for item in refusal_problems(host, [f"refusing to run, the folder: {reason}: {other}", REFUSAL_LAST])]
            else:
                check(problems, f"{what}: exit code", host.run().code, 0)
        finally:
            host.close()
            shutil.rmtree(other, ignore_errors=True)
    return problems


def case_a_missing_file_is_named_as_missing():
    problems = []
    for label, name in (("alarm.py", "alarm.py"), ("the schedules file", "schedules.json")):
        host = Host(state=STATE, real_acl=True)
        try:
            os.remove(host.where(name))
            expected = [f"refusing to run, {label} does not exist: {host.where(name)}"]
            problems += [f"{label}: {item}" for item in refusal_problems(host, expected)]
        finally:
            host.close()
    return problems


def case_the_reason_comes_before_the_path():
    """A message is cut at MESSAGE_LIMIT characters. The limit is lowered, so that a path of a usual length is cut."""
    problems = []
    host = Host(state=STATE, real_acl=True)
    try:
        make_writable(host.path, 0o757)
        reason = "it can be changed by WD" if os.name == "nt" else "every account can write it"
        prefix = f"refusing to run, the folder: {reason}: "
        document = document_of(host.run(patches=(("MESSAGE_LIMIT", 64),)))
        first = document["messages"][0]
        check(problems, "the start of the first message", first[: len(prefix)], prefix)
        check(problems, "the first message is cut", first.endswith("..."), True)
    finally:
        host.close()
    return problems


def case_whoami_and_icacls_are_the_ones_of_windows():
    """A whoami and an icacls that say every folder is fine come first on the search path and in the working folder, and the
    check still reads the folder with the programs of Windows (#488). Only Windows has these programs and looks in the working folder."""
    if os.name != "nt":
        return []
    problems = []
    host = Host(state="2026-01-15T08:10:00Z", real_acl=True)
    fakes = os.path.realpath(tempfile.mkdtemp())
    marker = os.path.join(fakes, "ran.txt")
    here = os.getcwd()
    try:
        for name in ("whoami", "icacls"):
            with open(os.path.join(fakes, name + ".bat"), "w", newline="") as handle:
                handle.write(f'@echo {name} >> "{marker}"\r\n@exit /b 0\r\n')
        host.environment["PATH"] = fakes + os.pathsep + os.environ.get("PATH", "")
        os.chdir(fakes)
        result = host.run()
        os.chdir(here)
        check(problems, "exit code", result.code, 0)
        check(problems, "a fake program ran", os.path.exists(marker), False)
    finally:
        os.chdir(here)
        host.close()
        shutil.rmtree(fakes, ignore_errors=True)
    return problems


def case_a_nul_in_a_setting_is_a_precondition():
    """A NUL in a path setting or in python reaches no file. The config check names the setting, and the job does not crash (#488, #560)."""
    problems = []
    for name in ("schedules", "state", "sent", "input", "output", "log", "alarm_script", "python"):
        host = Host(config={name: "a\0b"})
        try:
            result = host.run()
            check(problems, f"{name}: exit code", result.code, 1)
            try:
                document = document_of(result)
                check(problems, f"{name}: status and messages", [document["status"], document["messages"]], ["precondition", [f"the config setting {name} holds a NUL character"]])
            except ValueError:
                problems.append(f"{name}: no precondition document, the output was {result.lines}")
            check(problems, f"{name}: calls", host.calls(), [])
            check(problems, f"{name}: state", host.state(), STATE)
            check(problems, f"{name}: files written", sorted(item for item in os.listdir(host.path) if item in ("last-output.json", "alarm.log", "input.json", "sent.json")), [])
        finally:
            host.close()
    return problems


BOTH_CAN_WRITE = "its group or an ACL entry can write it, and every account can write it"
OTHER_ALARM = '#!/usr/bin/env python\nimport sys\nsys.stdout.write(\'{"status": "empty", "continue": true, "alarm": false, "alarms": [], "messages": []}\')\n'


def swap_link(link, target):
    os.remove(link)
    os.symlink(target, link)


def case_the_job_runs_and_reads_the_paths_it_checked():
    """The check reads the real path of a file, so the job must use that path and not the one as written: a link in a folder that
    others can write, swapped after the check, would otherwise decide which alarm.py or schedules file is used (#526). The swap is
    made by a step of the job that runs after the check. Each row gives the same alarm that the unswapped install gives."""
    if os.name == "nt":
        return []
    problems = []
    expected = [1, [MISSED_LINE, "run_alarm: status=ok alarms=1 new=1 exit=1"]]
    for what, kind, swapped_in in (
        ("alarm.py behind a link", "alarm_script", "load_state"),
        ("the schedules file behind a link", "schedules", "load_state"),
        ("the install behind a link, swapped after the check", "install", "load_state"),
        ("the install behind a link, swapped after the config is read", "install", "load_config"),
    ):
        opened, home, evil = open_folder(), open_folder(0o755), open_folder(0o755)
        link = os.path.join(opened, "link")
        host = Host(state=STATE, real_acl=True, folder=home)
        try:
            host_schedules = host.read("schedules.json")
            with open(os.path.join(evil, "alarm.py"), "w", encoding="utf-8") as handle:
                handle.write(OTHER_ALARM)
            with open(os.path.join(evil, "schedules.json"), "w", encoding="utf-8") as handle:
                handle.write("[]" if kind == "schedules" else host_schedules)
            with open(os.path.join(evil, "alarm-host.json"), "w", encoding="utf-8") as handle:
                handle.write(host.read("alarm-host.json"))
            for name in ("alarm.py", "schedules.json", "alarm-host.json"):
                os.chmod(os.path.join(evil, name), 0o644)
            argv = None
            if kind == "install":
                os.symlink(host.path, link)
                argv = ["run_alarm.py", "--config", os.path.join(link, "alarm-host.json")]
            else:
                good = open_folder(0o755)
                shutil.copyfile(host.where("alarm.py" if kind == "alarm_script" else "schedules.json"), os.path.join(good, "alarm.py" if kind == "alarm_script" else "schedules.json"))
                os.chmod(os.path.join(good, "alarm.py" if kind == "alarm_script" else "schedules.json"), 0o644)
                os.symlink(good, link)
                host.config[kind] = os.path.join(link, "alarm.py" if kind == "alarm_script" else "schedules.json")
                host.write("alarm-host.json", host.config)
            def swap_before_load_state(config, read_started):
                swap_link(link, evil)
                return REAL["load_state"](config, read_started)

            def swap_after_load_config(path):
                config = REAL["load_config"](path)
                swap_link(link, evil)
                return config

            replacement = swap_before_load_state if swapped_in == "load_state" else swap_after_load_config
            result = host.run(argv=argv, patches=((swapped_in, replacement),))
            check(problems, f"{what}: exit code and lines", [result.code, result.lines], expected)
        finally:
            host.close()
            for folder in (opened, home, evil):
                shutil.rmtree(folder, ignore_errors=True)
            if kind != "install":
                shutil.rmtree(good, ignore_errors=True)
    return problems


def case_a_folder_that_others_can_write_is_refused_wherever_it_is_above_the_install():
    """Two and three levels above the install, between the install and the folder of run_alarm.py, and the root (#560)."""
    if os.name == "nt":
        return []
    problems = []
    for levels in (2, 3):
        outer = open_folder()
        inside = outer
        for _ in range(levels - 1):
            inside = tempfile.mkdtemp(dir=inside)
            os.chmod(inside, 0o755)
        host = Host(state=STATE, real_acl=True, folder=inside)
        try:
            problems += [f"{levels} levels up: {item}" for item in refusal_problems(host, [f"refusing to run, a parent folder: {BOTH_CAN_WRITE}: {outer}", REFUSAL_LAST])]
        finally:
            host.close()
            shutil.rmtree(outer, ignore_errors=True)
    host = Host(state=STATE, real_acl=True)
    try:
        sub = os.path.join(host.path, "sub")
        deep = os.path.join(sub, "deep")
        os.makedirs(deep)
        os.chmod(sub, 0o777)
        os.chmod(deep, 0o755)
        shutil.copyfile(host.where("alarm.py"), os.path.join(deep, "alarm.py"))
        os.chmod(os.path.join(deep, "alarm.py"), 0o644)
        host.config["alarm_script"] = os.path.join(deep, "alarm.py")
        host.write("alarm-host.json", host.config)
        problems += [f"between the install and run_alarm.py: {item}" for item in refusal_problems(host, [f"refusing to run, a parent folder: {BOTH_CAN_WRITE}: {sub}", REFUSAL_LAST])]
    finally:
        host.close()
    host = Host(state=STATE, real_acl=True)
    try:
        root = os.path.abspath(os.sep)
        result = host.run(patches=(("others_can_write", lambda path, parent=False: "every account can write it" if path == root else None),))
        try:
            document = document_of(result)
            check(problems, "the root: status and messages", [document["status"], document["messages"]], ["precondition", [f"refusing to run, a parent folder: every account can write it: {root}", REFUSAL_LAST]])
        except ValueError:
            problems.append(f"the root: no precondition document, the output was {result.lines}")
    finally:
        host.close()
    return problems


def case_the_folder_of_a_file_gets_no_sticky_exception():
    """A 1777 folder passes only as a folder above the install. The check is run through the job, so a change in how it reads the folders is seen,
    and a 1777 folder that is also the folder of a file is refused wherever it is read first (#560)."""
    if os.name == "nt":
        return []
    problems = []
    host = Host(state=STATE, real_acl=True)
    try:
        os.chmod(host.path, 0o1777)
        problems += [f"the install folder: {item}" for item in refusal_problems(host, [f"refusing to run, the folder: {BOTH_CAN_WRITE}: {host.path}", REFUSAL_LAST])]
    finally:
        host.close()
    sticky = open_folder(0o1777)
    host = Host(state=STATE, real_acl=True, folder=sticky, config={"schedules": os.path.join(sticky, "schedules.json")})
    try:
        shutil.copyfile(host.where("schedules.json"), os.path.join(sticky, "schedules.json"))
        os.chmod(os.path.join(sticky, "schedules.json"), 0o644)
        problems += [f"a folder above the install that holds the schedules file: {item}" for item in refusal_problems(host, [f"refusing to run, the folder: {BOTH_CAN_WRITE}: {sticky}", REFUSAL_LAST])]
    finally:
        host.close()
        shutil.rmtree(sticky, ignore_errors=True)
    return problems


def case_a_config_or_schedules_file_behind_a_link_is_read_where_it_is():
    """The config and the schedules file are read where they really are, as alarm.py and run_alarm.py are (#560)."""
    if os.name == "nt":
        return []
    problems = []
    for name in ("alarm-host.json", "schedules.json"):
        host = Host(state=STATE, real_acl=True)
        other = open_folder()
        try:
            if name == "alarm-host.json":
                # A config that is a link keeps its settings where they are named, so each path is given in full.
                for setting, file in (("schedules", "schedules.json"), ("state", "state.json"), ("sent", "sent.json"), ("input", "input.json"), ("output", "last-output.json"), ("log", "alarm.log"), ("alarm_script", "alarm.py")):
                    host.config[setting] = host.where(file)
                host.write("alarm-host.json", host.config)
            real = os.path.join(other, name)
            shutil.copyfile(host.where(name), real)
            os.chmod(real, 0o644)
            os.remove(host.where(name))
            os.symlink(real, host.where(name))
            problems += [f"{name} behind a link: {item}" for item in refusal_problems(host, [f"refusing to run, the folder: {BOTH_CAN_WRITE}: {other}", REFUSAL_LAST])]
        finally:
            host.close()
            shutil.rmtree(other, ignore_errors=True)
    return problems


def case_an_acl_entry_that_can_write_is_refused_by_its_group_bits():
    """A POSIX ACL entry that gives another account write shows in the group bits through the mask. The reason says so (#488).
    A system or a file system without ACLs runs nothing here."""
    if os.name == "nt":
        return []
    problems = []
    host = Host(state=STATE, real_acl=True)
    try:
        # Version 2, then USER_OBJ rw-, USER 4242 rw-, GROUP_OBJ r--, MASK rw-, OTHER r--, each as tag, permissions, id.
        entries = [(1, 6, 0xFFFFFFFF), (2, 6, 4242), (4, 4, 0xFFFFFFFF), (0x10, 6, 0xFFFFFFFF), (0x20, 4, 0xFFFFFFFF)]
        blob = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, permissions, who) for tag, permissions, who in entries)
        try:
            os.setxattr(host.where("schedules.json"), "system.posix_acl_access", blob)
        except (AttributeError, OSError):
            return []
        line = f"refusing to run, the schedules file: its group or an ACL entry can write it: {host.where('schedules.json')}"
        problems += refusal_problems(host, [line, REFUSAL_LAST])
    finally:
        host.close()
    return problems


def case_windows_rights_of_a_default_folder_are_read():
    problems = []
    for what, sddl, sid, expected in (
        ("folder under a drive root", DEFAULT_FOLDER_SDDL, JOB_SID, ["AU"]),
        ("folder with its inheritance off", HARD_FOLDER_SDDL, JOB_SID, []),
        ("the job's account may change it", MODIFY_FOLDER_SDDL, JOB_SID, []),
        ("another account may change it", MODIFY_FOLDER_SDDL, "S-1-5-21-1-2-3-1002", [JOB_SID]),
        ("the account of the job is not known", f"D:PAI(A;OICI;0x1301bf;;;{JOB_SID})", None, [JOB_SID]),
        ("Users can create files", "D:PAI(A;OICI;FA;;;BA)(A;;0x100006;;;BU)", JOB_SID, ["BU"]),
        ("Everyone can write", "D:PAI(A;;GW;;;WD)", JOB_SID, ["WD"]),
        ("Users can delete", "D:PAI(A;;SD;;;BU)", JOB_SID, ["BU"]),
        ("Users can change the rights", "D:PAI(A;;WD;;;BU)", JOB_SID, ["BU"]),
        ("Users can take ownership", "D:PAI(A;;WO;;;BU)", JOB_SID, ["BU"]),
        ("Users can add a folder", "D:PAI(A;;0x4;;;BU)", JOB_SID, ["BU"]),
        ("Users hold LC", "D:PAI(A;CIID;LC;;;BU)", JOB_SID, ["BU"]),
        ("Users hold DC", "D:PAI(A;CIID;DC;;;BU)", JOB_SID, ["BU"]),
        ("Users have every right", "D:PAI(A;;GA;;;BU)", JOB_SID, ["BU"]),
        ("two accounts, in the order listed", "D:PAI(A;;FW;;;BU)(A;;FA;;;AU)", JOB_SID, ["BU", "AU"]),
        ("a SID that begins with the one of the update installer can write", f"D:PAI(A;;FA;;;{INSTALLER_LOOKALIKE})", JOB_SID, [INSTALLER_LOOKALIKE]),
        ("Creator Owner as an entry is trusted", "D:PAI(A;;FA;;;CO)(A;;FA;;;S-1-3-0)", JOB_SID, []),
        ("owner rights, the owner is Creator Owner", "O:COD:PAI(A;;FA;;;OW)", JOB_SID, ["OW (owned by CO)"]),
        ("the update installer and the administrator account", f"D:PAI(A;;FA;;;{INSTALLER})(A;;FA;;;LA)(A;;FA;;;S-1-5-18)(A;;FA;;;S-1-5-32-544)", JOB_SID, []),
        ("Users may only read", "D:PAI(A;OICI;FR;;;BU)(A;;GRGX;;;AU)", JOB_SID, []),
        ("an entry that is for the files inside only", "D:PAI(A;OICIIO;GW;;;BU)", JOB_SID, []),
        ("a deny entry", "D:PAI(D;;FW;;;BU)", JOB_SID, []),
        ("a null DACL, which gives every account full control", "D:NO_ACCESS_CONTROL", JOB_SID, ["WD"]),
        ("a null DACL with a flag", "D:PNO_ACCESS_CONTROL", JOB_SID, ["WD"]),
        ("an object allow entry for Users", "D:PAI(OA;;CC;bf967aba-0de6-11d0-a285-00aa003049e2;;BU)", JOB_SID, ["BU"]),
        ("an object allow entry for SYSTEM and the job's account", f"D:PAI(OA;;CC;;;SY)(OA;;CC;;;{JOB_SID})", JOB_SID, []),
        ("an object allow entry that is for the files inside only", "D:PAI(OA;OICIIO;CC;;;BU)", JOB_SID, []),
        # OWNER RIGHTS gives its rights to the owner (#488). icacls /save does not write the owner, so the job puts it in front.
        ("owner rights, the owner is the job's account", f"O:{JOB_SID}D:PAI(A;OICI;FA;;;OW)", JOB_SID, []),
        ("owner rights, the owner is Administrators", "O:BAG:SYD:PAI(A;OICI;FA;;;OW)", JOB_SID, []),
        ("owner rights, the owner is System", "O:SYD:PAI(A;;FA;;;OW)", JOB_SID, []),
        ("owner rights, the owner is the update installer", f"O:{INSTALLER}D:PAI(A;;FA;;;OW)", JOB_SID, []),
        ("owner rights by its SID, the owner is the job's account", f"O:{JOB_SID}D:PAI(A;;GW;;;S-1-3-4)", JOB_SID, []),
        ("owner rights, the owner is another account", "O:S-1-5-21-1-2-3-1002D:PAI(A;OICI;FA;;;OW)", JOB_SID, ["OW (owned by S-1-5-21-1-2-3-1002)"]),
        ("owner rights, the owner is Users", "O:BUD:PAI(A;;FA;;;OW)", JOB_SID, ["OW (owned by BU)"]),
        ("owner rights by its SID, the owner is another account", "O:BUD:PAI(A;;GW;;;S-1-3-4)", JOB_SID, ["S-1-3-4 (owned by BU)"]),
        ("owner rights, the job's account is not known", f"O:{JOB_SID}D:PAI(A;;FA;;;OW)", None, ["OW (owned by S-1-5-21-1-2-3-1001)"]),
        ("owner rights, no owner is given", "D:PAI(A;OICI;FA;;;OW)", JOB_SID, ["OW (no owner is given)"]),
        ("owner rights that only read, the owner is another account", "O:BUD:PAI(A;;GR;;;OW)", JOB_SID, []),
        ("owner rights for the files inside only, the owner is another account", "O:BUD:PAI(A;OICIIO;FA;;;OW)", JOB_SID, []),
        ("owner rights with another account that can write, in the order listed", f"O:{JOB_SID}D:PAI(A;;FA;;;OW)(A;;FW;;;BU)", JOB_SID, ["BU"]),
        ("an owner that is not trusted and no owner rights entry", "O:BUD:PAI(A;;FA;;;BA)", JOB_SID, []),
    ):
        try:
            check(problems, what, run_alarm.writers_in_sddl(sddl, sid), expected)
        except ValueError as error:
            problems.append(f"{what} raised {error}")
    return problems


def case_windows_rights_that_cannot_be_read_are_refused():
    problems = []
    for what, sddl, expected in (
        ("a right that SDDL names for a directory service", "D:PAI(A;;RP;;;BU)", "the right RP is not known"),
        ("no DACL", "O:BAG:BA", "no DACL"),
        ("an owner that is neither a name nor a SID", "O:XYZD:PAI(A;;FA;;;OW)", "no DACL"),
        ("an entry with 5 parts", "D:PAI(A;;FA;;BA)", "an entry with 5 parts"),
    ):
        try:
            run_alarm.writers_in_sddl(sddl, JOB_SID)
            problems.append(f"{what}: no refusal")
        except ValueError as error:
            check(problems, what, str(error), expected)
    return problems


def acl_tools(sddl, icacls_code=0, whoami=JOB_SID, missing=(), raw=None, name_line=None):
    """A run_process that answers for icacls /save and whoami, as Windows prints them: the name line, then the DACL line.
    `name_line` is the text of the name line, the base name of the path when it is not given."""
    def fake(command, timeout, label, env=None):
        # The job names each tool by its full path in the Windows system folder.
        name = os.path.basename(command[0]).lower().removesuffix(".exe")
        if name in missing:
            raise run_alarm.CommandMissing(f"{label} was not found")
        if name == "icacls":
            if raw is not None:
                with open(command[3], "wb") as handle:
                    handle.write(raw)
            elif sddl is not None:
                with open(command[3], "wb") as handle:
                    handle.write(f"{name_line or os.path.basename(command[1])}\r\n{sddl}\r\n\r\n".encode("utf-16-le"))
            return icacls_code, "", ""
        return (0, f'"host\\job","{whoami}"\r\n', "") if whoami else (1, "", "")
    return fake


def case_windows_rights_are_read_with_icacls():
    problems = []
    for what, tools, expected in (
        ("a default folder", acl_tools(DEFAULT_FOLDER_SDDL), "it can be changed by AU"),
        ("a hard folder", acl_tools(HARD_FOLDER_SDDL), None),
        # A path on drive D is written as a name line that starts with "D:", before the DACL line: the DACL is the line after
        # the name, so the writers of the default folder are still found, and a hard folder is still clear.
        ("a default folder on drive D", acl_tools(DEFAULT_FOLDER_SDDL, name_line="D:\\AlarmHost"), "it can be changed by AU"),
        ("a hard folder on drive D", acl_tools(HARD_FOLDER_SDDL, name_line="D:\\AlarmHost"), None),
        # A name that holds U+0085, U+2028 or U+2029 is still one name line (#65): the DACL is the line after it.
        *[(f"a default folder whose name holds U+{mark:04X}", acl_tools(DEFAULT_FOLDER_SDDL, name_line=f"C:\\Alarm{chr(mark)}Host"), "it can be changed by AU")
          for mark in (0x85, 0x2028, 0x2029)],
        # icacls /save writes UTF-16-LE with no byte order mark. A name that starts at U+0100 or above has no zero byte in its
        # first character, so the text is told as UTF-16 from the bytes as a whole, and the DACL line is still read (PR 82 review).
        *[(f"a default folder whose name starts with {label}", acl_tools(DEFAULT_FOLDER_SDDL, name_line=first + "AlarmHost"), "it can be changed by AU")
          for label, first in (("a Cyrillic letter", chr(0x0416)), ("a CJK character", chr(0x4E2D)), ("an emoji", chr(0x1F600)),
                               ("U+0100", chr(0x0100)), ("a control character", chr(0x01)))],
        # UTF-16 with a big-endian mark (FE FF) is read through the mark, as the text of icacls with a mark always was (PR 89 field-1 L1).
        ("a hard folder as UTF-16-BE with a mark", acl_tools(None, raw=b"\xfe\xff" + f"C:\\AlarmHost\r\n{HARD_FOLDER_SDDL}\r\n\r\n".encode("utf-16-be")), None),
        ("a default folder as UTF-16-BE with a mark", acl_tools(None, raw=b"\xfe\xff" + f"C:\\AlarmHost\r\n{DEFAULT_FOLDER_SDDL}\r\n\r\n".encode("utf-16-be")), "it can be changed by AU"),
        # A little-endian mark (FF FE) is read through the mark too. A read that treats a marked file as big-endian turns the text into
        # nonsense and loses the DACL line (PR 95 field-1 L3).
        ("a hard folder as UTF-16-LE with a mark", acl_tools(None, raw=b"\xff\xfe" + f"C:\\AlarmHost\r\n{HARD_FOLDER_SDDL}\r\n\r\n".encode("utf-16-le")), None),
        # LC and DC are the entries that a folder under a drive root carries for Users: on a folder the bits are add file (0x2) and add subfolder (0x4), which are write bits (PR 89 field-1 L2).
        # Each entry is one writer, so Users is named once for each of the two.
        ("a folder whose Users entries are LC and DC", acl_tools(LC_DC_FOLDER_SDDL), "it can be changed by BU, BU"),
        ("a folder whose only Users entry is LC", acl_tools(LC_DC_FOLDER_SDDL.replace("(A;CIID;DC;;;BU)", "")), "it can be changed by BU"),
        ("a folder whose only Users entry is DC", acl_tools(LC_DC_FOLDER_SDDL.replace("(A;CIID;LC;;;BU)", "")), "it can be changed by BU"),
        ("a name line and no DACL line", acl_tools(None, raw="D:\\AlarmHost\r\n\r\n".encode("utf-16-le")), "its rights could not be read: icacls wrote no DACL"),
        ("whoami fails", acl_tools(MODIFY_FOLDER_SDDL, whoami=None), f"it can be changed by {JOB_SID}"),
        ("whoami is missing", acl_tools(MODIFY_FOLDER_SDDL, missing=("whoami",)), f"it can be changed by {JOB_SID}"),
        ("icacls exits 5", acl_tools(None, icacls_code=5), "its rights could not be read: icacls exit code 5"),
        ("icacls writes no DACL", acl_tools("not a dacl"), "its rights could not be read: icacls wrote no DACL"),
        ("icacls is missing", acl_tools(None, missing=("icacls",)), "its rights could not be read: icacls was not found"),
        ("a right that is not known", acl_tools("D:PAI(A;;RP;;;BU)"), "its rights could not be read: the right RP is not known"),
        ("output of an odd length", acl_tools(None, raw="D:PAI".encode("utf-16-le") + b"\x00"), "its rights could not be read: icacls wrote text that cannot be decoded"),
        ("output with an unpaired surrogate", acl_tools(None, raw=b"D\x00:\x00\x00\xd8"), "its rights could not be read: icacls wrote text that cannot be decoded"),
    ):
        # The owner is read from Windows, which a case on another system has not got, so it is the one of a good install.
        with mock.patch.object(run_alarm, "run_process", tools), mock.patch.object(run_alarm, "windows_owner", lambda path: "BA"):
            check(problems, what, run_alarm.windows_reason("C:\\AlarmHost"), expected)
    return problems



def case_owner_rights_stand_for_the_owner_read_from_windows():
    """icacls /save has no owner, so windows_reason reads it and puts it in front of the DACL. An OWNER RIGHTS entry is
    refused for another owner and for an owner that cannot be read, and passes for the job's account (#488)."""
    problems = []
    owner_rights = f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)"
    for what, owner, expected in (
        ("the owner is the job's account", JOB_SID, None),
        ("the owner is Administrators", "BA", None),
        ("the owner is another account", "S-1-5-21-1-2-3-1002", "its owner S-1-5-21-1-2-3-1002 is not trusted, and it can be changed by OW (owned by S-1-5-21-1-2-3-1002)"),
        ("the owner cannot be read", None, "its owner could not be read, and it can be changed by OW (no owner is given)"),
    ):
        with mock.patch.object(run_alarm, "run_process", acl_tools(owner_rights)), \
                mock.patch.object(run_alarm, "windows_owner", lambda path, owner=owner: owner):
            check(problems, what, run_alarm.windows_reason("C:\\AlarmHost"), expected)
    return problems


def case_an_owner_that_is_not_trusted_is_refused():
    """The owner of a file or folder can change its rights, so it must be the job's account or a trusted trustee even when no OWNER
    RIGHTS entry is there. A missing owner is refused, and so is an owner that Windows does not give (#488)."""
    problems = []
    for what, sddl, sid, expected in (
        ("Users own it, no owner rights entry", "O:BUD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", JOB_SID, "its owner BU is not trusted"),
        ("another account owns it, named by its SID", "O:S-1-5-21-1-2-3-1002D:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner S-1-5-21-1-2-3-1002 is not trusted"),
        ("Everyone owns it", "O:WDD:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner WD is not trusted"),
        ("Authenticated Users own it", "O:AUD:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner AU is not trusted"),
        ("Creator Owner owns it", "O:COD:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner CO is not trusted"),
        ("the SID of Creator Owner owns it", "O:S-1-3-0D:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner S-1-3-0 is not trusted"),
        ("a SID that begins with the one of the update installer owns it", f"O:{INSTALLER_LOOKALIKE}D:PAI(A;OICI;FA;;;SY)", JOB_SID, f"its owner {INSTALLER_LOOKALIKE} is not trusted"),
        ("the job's account is not known", f"O:{JOB_SID}D:PAI(A;OICI;FA;;;SY)", None, f"its owner {JOB_SID} is not trusted"),
        ("the job's account owns it", f"O:{JOB_SID}D:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("Administrators own it", "O:BAG:SYD:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("System owns it", "O:SYD:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("the built-in administrator account owns it", "O:LAD:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("the SID of Administrators owns it", "O:S-1-5-32-544D:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("the update installer owns it", f"O:{INSTALLER}D:PAI(A;OICI;FA;;;SY)", JOB_SID, None),
        ("a null DACL does not hide the owner", "O:BUD:NO_ACCESS_CONTROL", JOB_SID, "its owner BU is not trusted"),
        ("no owner is given", "D:PAI(A;OICI;FA;;;SY)", JOB_SID, "its owner could not be read"),
    ):
        try:
            check(problems, what, run_alarm.owner_reason(sddl, sid), expected)
        except ValueError as error:
            problems.append(f"{what} raised {error}")
    for what, sddl in (("no DACL", "O:BAG:BA"), ("an owner that is neither a name nor a SID", "O:XYZD:PAI(A;;FA;;;SY)")):
        try:
            run_alarm.owner_reason(sddl, JOB_SID)
            problems.append(f"{what}: no refusal")
        except ValueError as error:
            check(problems, what, str(error), "no DACL")
    # windows_reason puts the owner that Windows gives in front of the DACL, and names the owner before the writers.
    for what, owner, sddl, expected in (
        ("Users own a hard folder", "BU", HARD_FOLDER_SDDL, "its owner BU is not trusted"),
        ("Authenticated Users own a hard folder", "AU", HARD_FOLDER_SDDL, "its owner AU is not trusted"),
        ("another account owns a hard folder", "S-1-5-21-1-2-3-1002", HARD_FOLDER_SDDL, "its owner S-1-5-21-1-2-3-1002 is not trusted"),
        ("another account owns a default folder", "S-1-5-21-1-2-3-1002", DEFAULT_FOLDER_SDDL, "its owner S-1-5-21-1-2-3-1002 is not trusted, and it can be changed by AU"),
        ("the job's account owns a hard folder", JOB_SID, HARD_FOLDER_SDDL, None),
        ("Administrators own a hard folder", "BA", HARD_FOLDER_SDDL, None),
        ("Windows gives no owner of a hard folder", None, HARD_FOLDER_SDDL, "its owner could not be read"),
    ):
        with mock.patch.object(run_alarm, "run_process", acl_tools(sddl)), mock.patch.object(run_alarm, "windows_owner", lambda path, owner=owner: owner):
            check(problems, what, run_alarm.windows_reason("C:\\AlarmHost"), expected)
    return problems


def case_an_install_file_with_an_owner_that_is_not_trusted_is_refused():
    """The refusal of an owner reads like the others: the reason, then the path, then the one line about who may change the files."""
    problems = []
    host = Host(state=STATE, real_acl=True)
    try:
        other = "S-1-5-21-1-2-3-1002"
        alarm = host.where("alarm.py")
        # Every file and folder has rights that only the job's account, System and Administrators hold. Only alarm.py has another owner.
        owners = lambda path: other if path == alarm else "BA"
        patches = [
            ("others_can_write", lambda path, parent=False: run_alarm.windows_reason(path)),
            ("windows_owner", owners),
            ("run_process", acl_tools(HARD_FOLDER_SDDL)),
            ("parent_folders", lambda folder: []),
        ]
        result = host.run(patches=patches)
        check(problems, "exit code", result.code, 1)
        try:
            document = document_of(result)
            check(problems, "status and messages", [document["status"], document["messages"]], [
                "precondition", [f"refusing to run, alarm.py: its owner {other} is not trusted: {alarm}", REFUSAL_LAST]])
        except ValueError:
            problems.append(f"no precondition document, the output was {result.lines}")
        check(problems, "calls", host.calls(), [])
    finally:
        host.close()
    return problems


def case_windows_owner_of_a_new_file_is_read():
    """The owner of a file the job just made is the job's account, Administrators or the built-in administrator account (LA, the account of a runner), by SID (#488).
    Only Windows has the call that reads it."""
    if os.name != "nt":
        return []
    problems = []
    folder = tempfile.mkdtemp()
    try:
        path = os.path.join(folder, "owned.txt")
        with open(path, "w") as handle:
            handle.write("x")
        owner = run_alarm.windows_owner(path)
        check(problems, "the owner is a SID or a name", owner is not None, True)
        check(problems, f"the owner {owner} is the job's account {run_alarm.windows_user_sid()}, Administrators or the built-in administrator", owner in (run_alarm.windows_user_sid(), "BA", "LA"), True)
        check(problems, "a missing file has no owner", run_alarm.windows_owner(os.path.join(folder, "missing.txt")), None)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return problems


def case_a_deadline_during_the_read_is_judged_by_the_next_check():
    """The deadline is 09:10:01, after the read began at 09:10:00.250 and before as_of 09:10:02.750. The run finished at 09:10:00.900, after the read."""
    problems = []
    late = dict(MORNING, due_within_seconds=7801)
    unfinished = dict(good_run(), finished_at=None, status="running", open_step="step-4")
    finished = dict(good_run(), finished_at="2026-01-15T09:10:00.900+00:00")
    host = Host(schedules=[late], state="2026-01-15T08:10:00Z", ledger={"morning-check": ledger_with([unfinished])})
    try:
        result = host.run()
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], STATE_AFTER, None, GOOD_NOTHING_DUE)
        host.ledger = {"morning-check": ledger_with([finished])}
        result = host.run(times=hours(1))
        judged(problems, host, result, 0, ["run_alarm: status=empty alarms=0 new=0 exit=0"], "empty", [], "2026-01-15T10:10:00.250Z", None, [])
        check(problems, "occurrences of the second check", [[o["scheduled_for"], o["state"]] for o in host.output()["occurrences"]], [["2026-01-15T07:00:00Z", "ok"]])
    finally:
        host.close()
    return problems


# Defective copies. Each one is a plausible mistake in the rule that its case guards.
def settle_state_first(config, output, sent, read_started, as_of, stdout):
    """A runner that moves the period first and saves the result after."""
    if run_alarm.moves_state(output["status"]):
        run_alarm.advance_state(config["state"], run_alarm.next_check_from(read_started, as_of))
    return REAL["settle"](config, output, sent, read_started, as_of, stdout)


def lenient_read_result(code, text):
    """Any status with a runs list is a read that worked."""
    real = REAL["read_result"](code, text)
    if real[1] is None or code != 0:
        return real
    doc = json.loads(text)
    return (doc["runs"], None, False) if isinstance(doc, dict) and isinstance(doc.get("runs"), list) else real


def failed_read_is_no_runs(code, text):
    real = REAL["read_result"](code, text)
    return ([], None, False) if real[1] is not None and not real[2] else real


def without(options):
    """A sqlcmd command with some arguments left out."""

    def command(config, query):
        arguments = REAL["sqlcmd_command"](config, query)
        for option in options:
            at = arguments.index(option[0])
            del arguments[at : at + len(option)]
        return arguments

    return command


def with_no_header_option(config, query):
    """The command with -h -1 after -y 0, which the ODBC sqlcmd 17 refuses."""
    arguments = REAL["sqlcmd_command"](config, query)
    at = arguments.index("-y") + 2
    arguments[at:at] = ["-h", "-1"]
    return arguments


def with_trim_option(config, query):
    """The command with -W after -y 0, which the ODBC sqlcmd 17 refuses."""
    arguments = REAL["sqlcmd_command"](config, query)
    at = arguments.index("-y") + 2
    arguments[at:at] = ["-W"]
    return arguments


def always_windows_authentication(config, query):
    arguments = REAL["sqlcmd_command"](config, query)
    at = arguments.index("-U") if "-U" in arguments else None
    if at is not None:
        arguments[at : at + 2] = ["-E"]
    return arguments


def run_process_without_alarm_timeout(command, timeout, label, env=None):
    return REAL["run_process"](command, None if label == "alarm.py" else timeout, label, env)


def run_process_without_environment(command, timeout, label, env=None):
    return REAL["run_process"](command, timeout, label)


def run_process_without_standard_error(command, timeout, label, env=None):
    code, stdout, stderr = REAL["run_process"](command, timeout, label, env)
    return code, stdout, ""


def environment_of_the_step(config, environ=None):
    return dict(os.environ if environ is None else environ)


def environment_without_sqlcmdheaders(config, environ=None):
    source = os.environ if environ is None else environ
    environment = {name: value for name, value in source.items() if name.upper() != "SQLCMDHEADERS"}
    if config["sql_login"]:
        environment["SQLCMDPASSWORD"] = source["SQLCMDPASSWORD"]
    return environment


def environment_cut_by_exact_case(config, environ=None):
    source = os.environ if environ is None else environ
    environment = {name: value for name, value in source.items() if not name.startswith("SQLCMD")}
    if config["sql_login"]:
        environment["SQLCMDPASSWORD"] = source["SQLCMDPASSWORD"]
    return environment


def environment_cut_by_name_part(config, environ=None):
    source = os.environ if environ is None else environ
    environment = {name: value for name, value in source.items() if "SQLCMD" not in name.upper()}
    if config["sql_login"]:
        environment["SQLCMDPASSWORD"] = source["SQLCMDPASSWORD"]
    return environment


def environment_with_no_password(config, environ=None):
    source = os.environ if environ is None else environ
    return {name: value for name, value in source.items() if not name.upper().startswith("SQLCMD")}


def environment_with_the_password_for_every_login(config, environ=None):
    source = os.environ if environ is None else environ
    environment = {name: value for name, value in source.items() if not name.upper().startswith("SQLCMD")}
    if PASSWORD_NAME in source:
        environment[PASSWORD_NAME] = source[PASSWORD_NAME]
    return environment


def environment_with_only_the_password(config, environ=None):
    source = os.environ if environ is None else environ
    return {"SQLCMDPASSWORD": source["SQLCMDPASSWORD"]} if config["sql_login"] else {}


def environment_cut_to_a_fixed_list(config, environ=None):
    source = os.environ if environ is None else environ
    fixed = ("SQLCMD", "SQLCMDHEADERS", "SQLCMDINI", "SQLCMDCOLSEP", "SQLCMDMAXVARTYPEWIDTH", "SQLCMDPASSWORD")
    environment = {name: value for name, value in source.items() if name.upper() not in fixed}
    if config["sql_login"]:
        environment["SQLCMDPASSWORD"] = source["SQLCMDPASSWORD"]
    return environment


def run_process_of_alarm_py_with_the_environment_of_sqlcmd(command, timeout, label, env=None):
    return REAL["run_process"](command, timeout, label, run_alarm.sqlcmd_environment({"sql_login": None}) if label == "alarm.py" else env)


def step_environment_without_only_the_password(source):
    return {name: value for name, value in source.items() if name != "SQLCMDPASSWORD"}


def judged_by_json_only(text, code, check_from, as_of):
    return json.loads(text)


def alarm_error_is_empty(config, check_from, as_of):
    output = REAL["run_alarm_process"](config, check_from, as_of)
    if output["status"] == "error":
        return {"status": "empty", "continue": True, "alarm": False, "alarms": [], "messages": []}
    return output


def sent_never_pruned(sent, alarms, new, status, unread=()):
    return list(sent) + [{"code": a.get("code"), "workflow": a.get("workflow"), "scheduled_for": a.get("scheduled_for")} for a in new]


def sent_cleared(sent, alarms, new, status, unread=()):
    return REAL["updated_sent"]([], alarms, new, status, unread)


def sent_only_when_judged(sent, alarms, new, status, unread=()):
    return REAL["updated_sent"](sent, alarms, new, status, unread) if status in run_alarm.JUDGED else list(sent)


def state_missing_is_now(config, read_started):
    return read_started if not os.path.exists(config["state"]) else REAL["load_state"](config, read_started)


def state_unreadable_is_missing(config, read_started):
    try:
        return REAL["load_state"](config, read_started)
    except run_alarm.SetupProblem:
        return read_started - timedelta(seconds=config["first_lookback_seconds"])


def naive_time_is_utc(value, where):
    if isinstance(value, str) and not value.endswith("Z") and "+" not in value[10:]:
        value += "Z"
    return REAL["parse_time"](value, where)


def schedules_missing_is_none(config):
    try:
        return REAL["load_schedules"](config)
    except run_alarm.SetupProblem:
        return []


def keeps_the_last_workflow_only(config, schedules, check_from, read_started):
    runs, read_error, errors = REAL["read_all"](config, schedules, check_from, read_started)
    names = run_alarm.workflow_names(schedules)
    last = [run for run in runs if run.get("workflow") == names[-1]]
    return last, read_error, errors


def shortest_window(check_from, schedules):
    dues = [schedule["due_within_seconds"] for schedule in schedules]
    return (check_from - timedelta(seconds=min(dues))).replace(microsecond=0)


def unreached_is_one_workflow(config, workflow, start, end):
    runs, error, unreachable = REAL["read_workflow"](config, workflow, start, end)
    return runs, error, False


def settle_moving_state_before(step):
    """A settle that moves the period before it saves the sent list ('sent') or adds the log line ('log')."""

    def settle(config, output, sent, read_started, as_of, stdout):
        status = output["status"]
        alarms = output.get("alarms", [])
        new = run_alarm.new_alarms(alarms, sent)
        code = run_alarm.exit_code(status, new)
        for line in run_alarm.report_lines(output, new):
            stdout.write(line + "\n")
        summary = f"status={status} alarms={len(alarms)} new={len(new)} exit={code}"
        stdout.write(f"run_alarm: {summary}\n")
        try:
            run_alarm.save_output(config["output"], output)
            if step == "log":
                run_alarm.advance_state(config["state"], read_started)
            run_alarm.append_log(config["log"], f"{run_alarm.time_text(as_of)} {summary} check_from={output.get('check_from')} read_started={run_alarm.time_text(read_started)}")
            entries = run_alarm.updated_sent(sent, alarms, new, status, output.get("unread_workflows") or ())
            if step == "sent":
                run_alarm.advance_state(config["state"], read_started)
            if entries != sent:
                run_alarm.save_sent(config["sent"], entries)
        except OSError as error:
            stdout.write(f"run_alarm: could not save the result: {error.strerror}: {error.filename}\n")
            return 1
        return code

    return settle


def sqlcmd_with_password_argument(config, query):
    arguments = REAL["sqlcmd_command"](config, query)
    at = arguments.index("-U") + 2
    arguments[at:at] = ["-P", os.environ.get("SQLCMDPASSWORD", "")]
    return arguments


def log_line_with_password(path, line):
    REAL["append_log"](path, line + " " + os.environ.get("SQLCMDPASSWORD", ""))


def schedule_off_dropped_after_any_check(sent, alarms, new, status, unread=()):
    return REAL["updated_sent"](sent, alarms, new, "ok", unread)


def schedule_off_dropped_only_when_judged(sent, alarms, new, status, unread=()):
    return REAL["updated_sent"](sent, alarms, new, "error" if status == "unavailable" else status, unread)


def schedule_off_dropped_after_any_unavailable(sent, alarms, new, status, unread=()):
    """The rule of the first release: an unavailable check drops a schedule_off even when no workflow was unread."""
    return REAL["updated_sent"](sent, alarms, new, status, unread or ("a workflow",))


def ok_without_runs_is_no_runs(code, text):
    real = REAL["read_result"](code, text)
    if code == 0 and real[1] is not None and json.loads(text).get("status") == "ok":
        return [], None, False
    return real


def main_that_exits_0_on_a_crash(argv=None, stdout=None):
    stdout = sys.stdout if stdout is None else stdout
    try:
        return run_alarm.run(sys.argv if argv is None else argv, stdout)
    except Exception as error:
        stdout.write(f"run_alarm: the check crashed: {type(error).__name__}: {run_alarm.short(error)}\n")
        return 0


def offset_sign_turned_round(value, where):
    if isinstance(value, str) and value[-6:-5] in ("+", "-"):
        value = value[:-6] + ("-" if value[-6] == "+" else "+") + value[-5:]
    return REAL["parse_time"](value, where)


def database_always_the_default(config, query):
    return REAL["sqlcmd_command"](dict(config, database="AgentWorkflowsLab"), query)


def window_not_in_utc(moment):
    return moment.strftime("%Y%m%d %H:%M:%S +00:00")


def lookback_always_an_hour(config, read_started):
    if not os.path.exists(config["state"]):
        return read_started - timedelta(seconds=3600)
    return REAL["load_state"](config, read_started)


def any_log_line(config):
    """Any line of alarm.log, judged or not, is an earlier check."""
    try:
        with open(config["log"], encoding="utf-8") as handle:
            return next(iter(handle), None)
    except FileNotFoundError:
        return None


def unreadable_log_is_no_earlier_check(config):
    try:
        return REAL["last_judged_line"](config)
    except run_alarm.SetupProblem:
        return None


def first_judged_line(config):
    try:
        with open(config["log"], encoding="utf-8") as handle:
            return next((line for line in handle if run_alarm.JUDGED_LOG_LINE.match(line)), None)
    except FileNotFoundError:
        return None


def log_line_without_read_started(path, line):
    REAL["append_log"](path, line.rsplit(" read_started=", 1)[0])


def message_without_read_started(config, line):
    return REAL["state_missing_message"](config, line.rsplit(" read_started=", 1)[0])


def message_with_the_values_last(config, line):
    """The shape of the message at 93ba373: the reason first and the values at the end, where a long file name cuts them."""
    fields = dict(field.split("=", 1) for field in line.split()[1:] if "=" in field)
    log = os.path.basename(config["log"])
    message = (
        f"the state file {os.path.basename(config['state'])} does not exist, but {log} shows "
        "an earlier check that judged a period. Write check_from in the state file by hand. "
        f"The safe value is the check_from of the last ok or empty line of {log}: {fields.get('check_from')}"
    )
    if "read_started" in fields:
        message += f". Its read_started is exact: {fields['read_started']}"
    return message


def message_with_the_values_after_the_reason(config, line):
    """The values in the first line but behind the reason: a case that only looks for them in the line passes it."""
    fields = dict(field.split("=", 1) for field in line.split()[1:] if "=" in field)
    state = os.path.basename(config["state"])
    log = os.path.basename(config["log"])
    return (
        f"the state file {state} does not exist, but {log} shows an earlier check that judged a period, "
        f"write check_from in {state} by hand (check_from={fields.get('check_from')} is safe, read_started={fields.get('read_started')} is exact)"
    )


def message_with_the_time_of_the_line(config, line):
    """The first time of the line is as_of, which is after the read began, so a stray run in between is never judged."""
    fields = line.split()
    named = next(field for field in fields if field.startswith("check_from="))
    return REAL["state_missing_message"](config, line.replace(named, "check_from=" + fields[0]))


# Plants of the rules for who can write the files (#488) and of the limit of the deadlines that a check judges (#497).
def posix_variant(group=True, world=True, owner=True):
    def reason(path, parent=False):
        info = os.stat(path)
        found = []
        if group and info.st_mode & stat.S_IWGRP:
            found.append("its group or an ACL entry can write it")
        if world and info.st_mode & stat.S_IWOTH:
            found.append("every account can write it")
        if owner and info.st_uid not in (0, os.geteuid()):
            found.append("another account owns it")
        return ", and ".join(found) if found else None
    return reason


def only_folders(path, parent=False):
    return REAL["others_can_write"](path, parent) if os.path.isdir(path) else None


def only_files(path, parent=False):
    return None if os.path.isdir(path) else REAL["others_can_write"](path, parent)


def without_file(index):
    return lambda config, config_path: [item for number, item in enumerate(REAL["files_to_check"](config, config_path)) if number != index]


def first_problem_only(config, config_path):
    try:
        return REAL["check_files_are_not_writable"](config, config_path)
    except run_alarm.SetupProblem as problem:
        raise run_alarm.SetupProblem(problem.messages[:1])


def check_that_gives_no_real_path(setting):
    """The check as it is, without the real path of one setting that it gives back: the job then uses that path as written (#526)."""
    def replaced(config, config_path):
        found = REAL["check_files_are_not_writable"](config, config_path)
        return {name: path for name, path in found.items() if name != setting}
    return replaced


def parents_above_run_alarm_only(folder):
    """Only the folders above the folder of run_alarm.py, so a folder between that one and the install is never read."""
    above = REAL["parent_folders"](os.path.dirname(run_alarm.SELF))
    return [parent for parent in REAL["parent_folders"](folder) if parent in above]


def real_path_but_not_for_schedules(path):
    return os.path.abspath(path) if os.path.basename(path) == "schedules.json" else REAL["real_path"](path)


def others_can_write_with_the_sticky_rule_for_every_read(path, parent=False):
    return REAL["others_can_write"](path, True)


def trusted_trustee_by_prefix(trustee, trusted_sid):
    return REAL["trusted_trustee"](trustee, trusted_sid) or trustee.startswith(run_alarm.TRUSTED_INSTALLER_SID)


def trusted_trustee_with_authenticated_users(trustee, trusted_sid):
    return trustee == "AU" or REAL["trusted_trustee"](trustee, trusted_sid)


def sddl_edited(old, new):
    return lambda sddl, sid: REAL["writers_in_sddl"](sddl.replace(old, new), sid)


def sddl_without_the_account(sddl, sid):
    return REAL["writers_in_sddl"](sddl, None)


def sddl_that_reads_what_it_does_not_know_as_safe(sddl, sid):
    try:
        return REAL["writers_in_sddl"](sddl, sid)
    except ValueError:
        return []


def windows_reason_that_reads_a_failure_as_safe(path):
    reason = REAL["windows_reason"](path)
    return None if reason and reason.startswith("its rights could not be read") else reason


def posix_reason_that_reads_a_failure_as_safe(path, parent=False):
    try:
        os.stat(path)
    except OSError:
        return None
    return REAL["posix_reason"](path, parent)


def posix_reason_with_no_sticky_rule(path, parent=False):
    return REAL["posix_reason"](path, False)


def posix_reason_with_the_sticky_rule_for_every_folder(path, parent=False):
    return REAL["posix_reason"](path, True)


def posix_reason_with_a_sticky_parent_of_anyone(path, parent=False):
    if parent and os.stat(path).st_mode & stat.S_ISVTX:
        return None
    return REAL["posix_reason"](path, parent)


def posix_reason_with_no_parent_read(path, parent=False):
    return None if parent else REAL["posix_reason"](path, parent)


def sddl_without_the_owner(sddl, sid):
    return REAL["writers_in_sddl"](re.sub(r"^O:(?:S-[0-9-]+|[A-Z]{2})", "", sddl), sid)


def owner_reason_that_trusts_every_owner(sddl, sid):
    REAL["owner_reason"](sddl, sid)
    return None


def owner_reason_that_trusts_a_missing_owner(sddl, sid):
    return None if SDDL_NO_OWNER.match(sddl) else REAL["owner_reason"](sddl, sid)


def owner_reason_without_the_job_account(sddl, sid):
    return REAL["owner_reason"](sddl, None)


def owner_reason_that_trusts_a_sid(sddl, sid):
    return None if re.match(r"^O:S-", sddl) else REAL["owner_reason"](sddl, sid)


def windows_reason_that_names_only_the_writers(path):
    reason = REAL["windows_reason"](path)
    if reason and reason.startswith("its owner"):
        parts = reason.split(", and ", 1)
        return parts[1] if len(parts) > 1 else None
    return reason


SDDL_NO_OWNER = re.compile(r"^D:")


def windows_owner_that_is_not_read(path):
    return None


def windows_reason_that_does_not_read_the_owner(path):
    with mock.patch.object(run_alarm, "windows_owner", windows_owner_that_is_not_read):
        return REAL["windows_reason"](path)


def sddl_with_a_null_dacl_read_as_safe(sddl, sid):
    return [] if "NO_ACCESS_CONTROL" in sddl else REAL["writers_in_sddl"](sddl, sid)


def files_in_the_folder_of_run_alarm(config, config_path):
    folder = os.path.dirname(run_alarm.SELF)
    return [(what, os.path.join(folder, os.path.basename(path))) for what, path in REAL["files_to_check"](config, config_path)]


def bare_whoami(name):
    return "whoami" if name == "whoami.exe" else REAL["system_tool"](name)


def bare_icacls(name):
    return "icacls" if name == "icacls.exe" else REAL["system_tool"](name)


DEFECTS = [
    ("the next period starts at as_of, not at the time before the first call", "next_check_from", lambda read_started, as_of: as_of, "case_runs_of_every_workflow_are_joined"),
    ("the period never moves", "moves_state", lambda status: False, "case_good_read"),
    ("the period moves after a check that did not read every workflow", "moves_state", lambda status: True, "case_one_workflow_failed"),
    ("the period moves before the result is saved", "settle", settle_state_first, "case_output_not_saved"),
    ("as_of is the time before the first call", "take_as_of", lambda: READ_STARTED, "case_good_read"),
    ("a failed read becomes no runs", "read_result", failed_read_is_no_runs, "case_cut_json"),
    ("a status other than ok or empty is a read that worked", "read_result", lenient_read_result, "case_unknown_status"),
    ("a missing sqlcmd is the error of one workflow", "read_workflow", unreached_is_one_workflow, "case_no_sqlcmd"),
    ("a client error does not stop the calls", "is_unreachable", lambda text: False, "case_ledger_unreachable"),
    ("a query timeout stops every call", "is_unreachable", lambda text: "Sqlcmd: Error:" in text, "case_query_timeout_is_one_workflow"),
    ("a sqlcmd call has no time limit", "sqlcmd_time_limit", lambda config: None, "case_sqlcmd_timeout"),
    ("the alarm.py process has no time limit", "run_process", run_process_without_alarm_timeout, "case_alarm_timeout"),
    ("sqlcmd cuts the JSON at 256 characters", "sqlcmd_command", without([("-y", "0")]), "case_good_read"),
    ("sqlcmd is told -h -1 as well as -y 0, which it refuses", "sqlcmd_command", with_no_header_option, "case_good_read"),
    ("sqlcmd is started with the step's own environment", "sqlcmd_environment", environment_of_the_step, "case_sqlcmd_does_not_see_its_variables"),
    ("only SQLCMDHEADERS is taken out of the environment of sqlcmd", "sqlcmd_environment", environment_without_sqlcmdheaders, "case_sqlcmd_does_not_see_its_variables"),
    ("the environment of sqlcmd is built and then not passed to it", "run_process", run_process_without_environment, "case_sqlcmd_does_not_see_its_variables"),
    ("SQLCMD variables are found by exact upper case, so sqlcmdini stays", "sqlcmd_environment", environment_cut_by_exact_case, "case_sqlcmd_environment_is_chosen_by_name"),
    ("every name that holds SQLCMD is taken out, so MYSQLCMD goes too", "sqlcmd_environment", environment_cut_by_name_part, "case_sqlcmd_environment_is_chosen_by_name"),
    ("a SQL login gets no SQLCMDPASSWORD", "sqlcmd_environment", environment_with_no_password, "case_sql_login_is_not_windows_authentication"),
    ("Windows authentication still passes SQLCMDPASSWORD on", "sqlcmd_environment", environment_with_the_password_for_every_login, "case_sqlcmd_environment_is_chosen_by_name"),
    ("only six names that start with SQLCMD are taken out of the environment of sqlcmd, as a fixed list", "sqlcmd_environment", environment_cut_to_a_fixed_list, "case_sqlcmd_environment_is_chosen_by_name"),
    ("the alarm.py call gets the environment of the sqlcmd call, with no SQLCMD variable", "run_process", run_process_of_alarm_py_with_the_environment_of_sqlcmd, "case_alarm_py_keeps_the_environment_of_the_step"),
    ("sqlcmd gets only SQLCMDPASSWORD, no PATH", "sqlcmd_environment", environment_with_only_the_password, "case_sqlcmd_environment_is_chosen_by_name"),
    ("the message of sqlcmd on standard error is not read", "run_process", run_process_without_standard_error, "case_sqlcmd_refuses_an_option"),
    ("sqlcmd is told -W as well as -y 0, which it refuses", "sqlcmd_command", with_trim_option, "case_good_read"),
    ("sqlcmd has no login or query time limit", "sqlcmd_command", without([("-l", "15"), ("-t", "30")]), "case_good_read"),
    ("a SQL login in the config is ignored and sqlcmd uses Windows authentication", "sqlcmd_command", always_windows_authentication, "case_sql_login_is_not_windows_authentication"),
    ("a workflow name is put in the query as it is", "literal", lambda text: text, "case_sent_keys"),
    ("the read starts at check_from", "window_start", lambda check_from, schedules: check_from, "case_good_read"),
    ("the read starts one shortest deadline before check_from", "window_start", shortest_window, "case_sent_keys"),
    ("the exit code of alarm.py is not checked", "judged_document", judged_by_json_only, "case_alarm_exit_code_does_not_match"),
    ("an error of alarm.py is an empty check", "run_alarm_process", alarm_error_is_empty, "case_alarm_crash"),
    ("a new alarm exits 0", "exit_code", lambda status, new: 0 if status in run_alarm.JUDGED else 1, "case_empty_read_with_a_due_time"),
    ("a status that is not ok or empty exits 0 when it has no new alarm", "exit_code", lambda status, new: 1 if new else 0, "case_no_sqlcmd"),
    ("an alarm that was raised before exits 1", "exit_code", lambda status, new: 0 if status == "empty" else 1, "case_repeated_alarm_exits_0"),
    ("an alarm that was raised before is raised again", "new_alarms", lambda alarms, sent: list(alarms), "case_repeated_alarm_exits_0"),
    ("an alarm is held back by its code and workflow alone", "alarm_key", lambda alarm: (alarm.get("code"), alarm.get("workflow")), "case_sent_keys"),
    ("an alarm is held back by its code and time alone", "alarm_key", lambda alarm: (alarm.get("code"), alarm.get("scheduled_for")), "case_sent_keys"),
    ("an alarm that was raised is not remembered", "updated_sent", lambda sent, alarms, new, status, unread=(): list(sent), "case_empty_read_with_a_due_time"),
    ("alarms are remembered only after a check that read every workflow", "updated_sent", sent_only_when_judged, "case_one_workflow_failed"),
    ("a schedule_off is remembered for ever", "updated_sent", sent_never_pruned, "case_schedule_off_is_raised_once"),
    ("the remembered alarms are cleared at each check", "updated_sent", sent_cleared, "case_schedule_off_is_raised_once"),
    ("a missing state file starts the period now", "load_state", state_missing_is_now, "case_state_missing"),
    ("a state file that cannot be read counts as missing", "load_state", state_unreadable_is_missing, "case_state_unreadable"),
    ("a time with no offset in the state file reads as UTC", "parse_time", naive_time_is_utc, "case_state_without_an_offset"),
    ("a missing schedules file is an empty list", "load_schedules", schedules_missing_is_none, "case_schedules_missing"),
    ("a sent file that cannot be read counts as empty", "load_sent", lambda config: [], "case_sent_file_unreadable"),
    ("a setting that the script does not know is ignored", "SETTINGS", dict(run_alarm.SETTINGS, sqlcmd_timeout=None), "case_config_problems"),
    ("only the runs of the last workflow are sent", "read_all", keeps_the_last_workflow_only, "case_runs_of_every_workflow_are_joined"),
    ("the SQL login password is a sqlcmd argument", "sqlcmd_command", sqlcmd_with_password_argument, "case_sql_login_is_not_windows_authentication"),
    ("the SQL login password is written to alarm.log", "append_log", log_line_with_password, "case_sql_login_is_not_windows_authentication"),
    ("a SQL login with no password in the environment still calls sqlcmd", "check_login_password", lambda config: None, "case_sql_login_without_a_password"),
    ("alarm.py says empty and stop and the check believes it", "continue_matches_status", lambda output: True, "case_alarm_empty_that_says_stop"),
    ("alarm.py says ok and lists no alarm and the check believes it", "ok_lists_an_alarm", lambda output: True, "case_alarm_ok_that_lists_no_alarm"),
    ("a schedule_off is dropped only after an ok or empty check", "updated_sent", schedule_off_dropped_only_when_judged, "case_schedule_off_after_an_unavailable_check"),
    ("a schedule_off is dropped after any check, judged or not", "updated_sent", schedule_off_dropped_after_any_check, "case_schedule_off_is_kept_when_alarm_py_crashes"),
    ("a missing state file with a log of an earlier check starts an hour back", "last_judged_line", lambda config: None, "case_state_missing_after_an_earlier_check"),
    ("any alarm.log blocks a missing state file, even one with no judged check", "last_judged_line", any_log_line, "case_state_missing_after_a_failed_first_check"),
    ("the period moves before the sent list is saved", "settle", settle_moving_state_before("sent"), "case_sent_not_saved"),
    ("the period moves before the log line is added", "settle", settle_moving_state_before("log"), "case_log_not_saved"),
    ("an ok result with no runs list is no runs", "read_result", ok_without_runs_is_no_runs, "case_ok_without_runs"),
    ("a crash after the read exits 0", "main", main_that_exits_0_on_a_crash, "case_crash_after_the_read"),
    ("the sign of an offset in the state file is turned round", "parse_time", offset_sign_turned_round, "case_state_with_an_offset"),
    ("the read window is not put in UTC", "sql_time", window_not_in_utc, "case_state_with_an_offset"),
    ("a missing state always starts an hour back", "load_state", lookback_always_an_hour, "case_first_lookback_setting"),
    ("a $(name) in a workflow name is read as a variable", "sqlcmd_command", without([("-x",)]), "case_good_read"),
    ("the database setting is ignored", "sqlcmd_command", database_always_the_default, "case_settings_are_used"),
    ("sqlcmd writes in the code page of the console", "sqlcmd_command", without([("-f", "65001")]), "case_workflow_name_outside_ascii"),
    ("an unavailable check drops a schedule_off even when it read no workflow", "updated_sent", schedule_off_dropped_after_any_unavailable, "case_schedule_off_is_kept_when_the_ledger_is_unreachable"),
    ("an alarm.log that cannot be read counts as no earlier check", "last_judged_line", unreadable_log_is_no_earlier_check, "case_log_unreadable"),
    ("the alarm.log line has no read_started", "append_log", log_line_without_read_started, "case_good_read"),
    ("the lost state message is built from the first judged line, not the last", "last_judged_line", first_judged_line, "case_state_missing_names_read_started"),
    ("the lost state message leaves out read_started", "state_missing_message", message_without_read_started, "case_state_missing_names_read_started"),
    ("the lost state message names the time of the log line, not its check_from", "state_missing_message", message_with_the_time_of_the_line, "case_state_missing_after_an_earlier_check"),
    ("the lost state message puts its values at the end, where a long file name cuts them", "state_missing_message", message_with_the_values_last, "case_state_missing_message_keeps_its_values_with_a_long_log_name"),
    ("the lost state message puts its values behind the reason", "state_missing_message", message_with_the_values_after_the_reason, "case_state_missing_message_keeps_its_values_with_a_long_log_name"),
    ("a group that can write a file is not refused", "posix_reason", posix_variant(group=False), "case_a_file_that_others_can_write_is_refused"),
    ("every account that can write a file is not refused", "posix_reason", posix_variant(world=False), "case_a_file_that_others_can_write_is_refused"),
    ("a file owned by another account is not refused", "posix_reason", posix_variant(owner=False), "case_a_file_owned_by_another_account_is_refused"),
    ("no file is ever refused", "others_can_write", lambda path, parent=False: None, "case_a_file_that_others_can_write_is_refused"),
    ("every file is refused", "others_can_write", lambda path, parent=False: "x", "case_a_good_install_is_run"),
    ("only the folders are checked", "others_can_write", only_folders, "case_a_file_that_others_can_write_is_refused"),
    ("only the files are checked", "others_can_write", only_files, "case_a_file_that_others_can_write_is_refused"),
    ("run_alarm.py is not checked", "files_to_check", without_file(0), "case_a_file_that_others_can_write_is_refused"),
    ("the config is not checked", "files_to_check", without_file(1), "case_a_file_that_others_can_write_is_refused"),
    ("alarm.py is not checked", "files_to_check", without_file(2), "case_a_file_that_others_can_write_is_refused"),
    ("the schedules file is not checked", "files_to_check", without_file(3), "case_a_file_that_others_can_write_is_refused"),
    ("the check finds a file and does not stop the job", "check_files_are_not_writable", lambda config, config_path: None, "case_a_file_that_others_can_write_is_refused"),
    ("only the first file that others can write is named", "check_files_are_not_writable", first_problem_only, "case_every_file_that_others_can_write_is_named"),
    ("the right to change the rights of a file is not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x40000, "case_windows_rights_of_a_default_folder_are_read"),
    ("the right to delete a file is not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x10000, "case_windows_rights_of_a_default_folder_are_read"),
    ("the right to take ownership of a file is not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x80000, "case_windows_rights_of_a_default_folder_are_read"),
    ("the generic write right is not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x40000000, "case_windows_rights_of_a_default_folder_are_read"),
    ("the generic all rights are not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x10000000, "case_windows_rights_of_a_default_folder_are_read"),
    ("the right to add a folder is not counted", "WINDOWS_WRITE_BITS", run_alarm.WINDOWS_WRITE_BITS & ~0x4, "case_windows_rights_of_a_default_folder_are_read"),
    ("an entry that is for the files inside only is counted", "writers_in_sddl", sddl_edited("IO", ""), "case_windows_rights_of_a_default_folder_are_read"),
    ("a deny entry is counted as a grant", "writers_in_sddl", sddl_edited("(D;", "(A;"), "case_windows_rights_of_a_default_folder_are_read"),
    ("the account of the job is not trusted", "writers_in_sddl", sddl_without_the_account, "case_windows_rights_of_a_default_folder_are_read"),
    ("System is not trusted", "writers_in_sddl", sddl_edited(";SY)", ";S-9-9)"), "case_windows_rights_of_a_default_folder_are_read"),
    ("Administrators are not trusted", "writers_in_sddl", sddl_edited(";BA)", ";S-9-9)"), "case_windows_rights_of_a_default_folder_are_read"),
    ("the account that installs updates is not trusted", "writers_in_sddl", sddl_edited(INSTALLER, "S-9-9"), "case_windows_rights_of_a_default_folder_are_read"),
    ("a right that is not known counts as no write", "writers_in_sddl", sddl_that_reads_what_it_does_not_know_as_safe, "case_windows_rights_that_cannot_be_read_are_refused"),
    ("rights that icacls could not give are read as safe", "windows_reason", windows_reason_that_reads_a_failure_as_safe, "case_windows_rights_are_read_with_icacls"),
    ("a deadline between the start of the read and as_of is judged by this check", "judge_limit", lambda read_started, as_of: as_of, "case_a_deadline_during_the_read_is_judged_by_the_next_check"),
    ("a link is not followed, so a file is read where its link is", "real_path", os.path.abspath, "case_a_file_reached_through_a_link_is_read_where_it_really_is"),
    ("a link is not followed, so an install folder is read where its link is", "real_path", os.path.abspath, "case_an_install_under_a_folder_that_others_can_write_is_refused"),
    ("only the folder of each file is read, no folder above it", "parent_folders", lambda folder: [], "case_an_install_under_a_folder_that_others_can_write_is_refused"),
    ("a parent that others can write passes without the sticky bit", "posix_reason", posix_reason_with_no_parent_read, "case_a_parent_folder_may_be_shared_only_with_the_sticky_bit"),
    ("a parent with the sticky bit is refused as one with no sticky bit is", "posix_reason", posix_reason_with_no_sticky_rule, "case_a_parent_folder_may_be_shared_only_with_the_sticky_bit"),
    ("a parent with the sticky bit is refused as one with no sticky bit is, so an install under /tmp is refused", "posix_reason", posix_reason_with_no_sticky_rule, "case_an_install_under_a_sticky_folder_is_run"),
    ("a sticky parent passes whoever owns it", "posix_reason", posix_reason_with_a_sticky_parent_of_anyone, "case_a_parent_folder_may_be_shared_only_with_the_sticky_bit"),
    ("the sticky bit lets the folder of the files pass too", "posix_reason", posix_reason_with_the_sticky_rule_for_every_folder, "case_a_parent_folder_may_be_shared_only_with_the_sticky_bit"),
    ("a file whose mode cannot be read passes", "posix_reason", posix_reason_that_reads_a_failure_as_safe, "case_rights_that_cannot_be_read_on_a_system_with_modes_are_refused"),
    ("whoami is found through the search path", "system_tool", bare_whoami, "case_whoami_and_icacls_are_the_ones_of_windows"),
    ("icacls is found through the search path", "system_tool", bare_icacls, "case_whoami_and_icacls_are_the_ones_of_windows"),
    ("a null DACL reads as safe", "writers_in_sddl", sddl_with_a_null_dacl_read_as_safe, "case_windows_rights_of_a_default_folder_are_read"),
    ("an object allow entry reads as safe", "writers_in_sddl", sddl_edited("(OA;", "(D;"), "case_windows_rights_of_a_default_folder_are_read"),
    ("owner rights are always trusted", "writers_in_sddl", sddl_edited(";OW)", ";SY)"), "case_windows_rights_of_a_default_folder_are_read"),
    ("owner rights are always a writer", "writers_in_sddl", sddl_without_the_owner, "case_windows_rights_of_a_default_folder_are_read"),
    ("the owner is not put in front of the DACL", "windows_reason", windows_reason_that_does_not_read_the_owner, "case_owner_rights_stand_for_the_owner_read_from_windows"),
    ("the owner of a file is not read from Windows", "windows_owner", windows_owner_that_is_not_read, "case_windows_owner_of_a_new_file_is_read"),
    ("an owner that is not trusted passes", "owner_reason", owner_reason_that_trusts_every_owner, "case_an_owner_that_is_not_trusted_is_refused"),
    ("an owner that is not trusted passes the check of an install file", "owner_reason", owner_reason_that_trusts_every_owner, "case_an_install_file_with_an_owner_that_is_not_trusted_is_refused"),
    ("a missing owner passes", "owner_reason", owner_reason_that_trusts_a_missing_owner, "case_an_owner_that_is_not_trusted_is_refused"),
    ("the job's account is not trusted as an owner", "owner_reason", owner_reason_without_the_job_account, "case_an_owner_that_is_not_trusted_is_refused"),
    ("an owner given by its SID passes", "owner_reason", owner_reason_that_trusts_a_sid, "case_an_owner_that_is_not_trusted_is_refused"),
    ("only the writers are named when the owner is not trusted", "windows_reason", windows_reason_that_names_only_the_writers, "case_an_owner_that_is_not_trusted_is_refused"),
    ("each file is read in the folder of run_alarm.py", "files_to_check", files_in_the_folder_of_run_alarm, "case_a_schedules_file_in_another_folder_is_checked_where_it_is"),
    # From field-2's review of PR 526 at 82ab11d: the job runs the paths it checked (#526), and the plants M1, M3, M4, M6, M7, M15 and Q3 that no case caught (#560).
    ("alarm.py is run by the path as written", "check_files_are_not_writable", check_that_gives_no_real_path("alarm_script"), "case_the_job_runs_and_reads_the_paths_it_checked"),
    ("the schedules file is read by the path as written", "check_files_are_not_writable", check_that_gives_no_real_path("schedules"), "case_the_job_runs_and_reads_the_paths_it_checked"),
    ("the config is read by the path as written", "config_path_of", lambda argv: os.path.abspath(argv[2]), "case_the_job_runs_and_reads_the_paths_it_checked"),
    ("M1 only the nearest folder above the install is read", "parent_folders", lambda folder: REAL["parent_folders"](folder)[:1], "case_a_folder_that_others_can_write_is_refused_wherever_it_is_above_the_install"),
    ("M3 only the folders above the folder of run_alarm.py are read", "parent_folders", parents_above_run_alarm_only, "case_a_folder_that_others_can_write_is_refused_wherever_it_is_above_the_install"),
    ("M15 the walk up stops below the root", "parent_folders", lambda folder: REAL["parent_folders"](folder)[:-1], "case_a_folder_that_others_can_write_is_refused_wherever_it_is_above_the_install"),
    ("M4 the sticky rule is used for the folder of the files", "others_can_write", others_can_write_with_the_sticky_rule_for_every_read, "case_the_folder_of_a_file_gets_no_sticky_exception"),
    ("a folder is read once, by whichever rule comes first", "read_key", lambda target, parent: target, "case_the_folder_of_a_file_gets_no_sticky_exception"),
    ("M6 the config is read where its link is", "config_path_of", lambda argv: os.path.abspath(argv[2]), "case_a_config_or_schedules_file_behind_a_link_is_read_where_it_is"),
    ("M7 the schedules file is read where its link is", "real_path", real_path_but_not_for_schedules, "case_a_config_or_schedules_file_behind_a_link_is_read_where_it_is"),
    ("Q3 Authenticated Users pass as an owner", "trusted_trustee", trusted_trustee_with_authenticated_users, "case_an_owner_that_is_not_trusted_is_refused"),
    ("Creator Owner passes as an owner", "trusted_owner", lambda owner, trusted_sid: REAL["trusted_trustee"](owner, trusted_sid), "case_an_owner_that_is_not_trusted_is_refused"),
    ("a SID that begins with the one of the update installer passes as an owner", "trusted_trustee", trusted_trustee_by_prefix, "case_an_owner_that_is_not_trusted_is_refused"),
    ("a SID that begins with the one of the update installer passes as a writer", "trusted_trustee", trusted_trustee_by_prefix, "case_windows_rights_of_a_default_folder_are_read"),
    ("Creator Owner as the owner passes for owner rights", "trusted_owner", lambda owner, trusted_sid: REAL["trusted_trustee"](owner, trusted_sid), "case_windows_rights_of_a_default_folder_are_read"),
    ("a NUL in a setting is not refused", "settings_with_a_nul", lambda config: [], "case_a_nul_in_a_setting_is_a_precondition"),
]
CASES = [name for name in globals() if name.startswith("case_")]
# These cases read file owners, make links or read the folders above an install, which the check does not do on Windows, so they run nothing there.
# Neither does a plant of posix_reason, unless its case gives the modes itself.
POSIX_ONLY_CASES = (
    "case_a_file_owned_by_another_account_is_refused", "case_a_file_reached_through_a_link_is_read_where_it_really_is",
    "case_an_install_under_a_folder_that_others_can_write_is_refused", "case_an_install_under_a_sticky_folder_is_run",
    "case_an_acl_entry_that_can_write_is_refused_by_its_group_bits",
    "case_the_job_runs_and_reads_the_paths_it_checked", "case_a_folder_that_others_can_write_is_refused_wherever_it_is_above_the_install",
    "case_the_folder_of_a_file_gets_no_sticky_exception", "case_a_config_or_schedules_file_behind_a_link_is_read_where_it_is",
)
PORTABLE_POSIX_CASES = ("case_a_parent_folder_may_be_shared_only_with_the_sticky_bit", "case_rights_that_cannot_be_read_on_a_system_with_modes_are_refused")
# This case needs the programs of Windows and a working folder that is searched, so it runs nothing elsewhere, and neither does its plant.
WINDOWS_ONLY_CASES = ("case_whoami_and_icacls_are_the_ones_of_windows", "case_windows_owner_of_a_new_file_is_read")

# Each plant of the fake is (what, old text, new text, case). The text is in fake_sqlcmd.py once. Field-1's plants 07 to 10 and 12 on PR 125 are the
# first five (#133): the refusal removed, the refusal only for -h -1, its message changed, its exit code 0, and rows printed after it.
FAKE_DEFECTS = [
    ("the fake never refuses -h with -y 0", 'if unlimited and (h is not None or "SQLCMDHEADERS" in os.environ):', "if False:", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake refuses -h with -y 0 for -h -1 only", "h is not None or", 'h == "-1" or', "case_fake_refuses_what_sqlcmd_refuses"),
    ("the message of the -h refusal is changed", "Sqlcmd: The -h and the -y 0 options are mutually exclusive.", "Sqlcmd: bad options.", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the -h refusal exits 0", 'exclusive.\\n")\n        return 1\n    if y is not', 'exclusive.\\n")\n        return 0\n    if y is not', "case_fake_refuses_what_sqlcmd_refuses"),
    ("the -h refusal also prints rows and exits 0", 'exclusive.\\n")\n        return 1\n    if y is not', 'exclusive.\\n")\n        sys.stdout.write("{}\\n")\n        return 0\n    if y is not', "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake's -h refusal is gone, which a call through run_alarm.py shows", 'if unlimited and (h is not None or "SQLCMDHEADERS" in os.environ):', "if False:", "case_sqlcmd_refuses_an_option"),
    ("the joined forms -h-1 and -y0 are not read", 'if arg.startswith("-" + letter) and len(arg) > 2:', "if False:", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the joined form -y0 is not read, so the header and the cut stay", 'if arg.startswith("-" + letter) and len(arg) > 2:', "if False:", "case_fake_header_and_cut_follow_the_options"),
    ("the fake does not take SQLCMDHEADERS for -h", ' or "SQLCMDHEADERS" in os.environ', "", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake never refuses -W with -y", 'if y is not None and "-W" in args:', "if False:", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake refuses -W alone", 'if y is not None and "-W" in args:', 'if "-W" in args:', "case_fake_refuses_what_sqlcmd_refuses"),
    ("the message of the -W refusal is changed", "Sqlcmd: The -W and the -y/-Y options are mutually exclusive.", "Sqlcmd: bad options.", "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake prints a header line for -h -1 alone", 'if h != "-1":', "if True:", "case_fake_header_and_cut_follow_the_options"),
    ("the fake prints no header line without -y 0 and -h -1", 'if h != "-1":', "if False:", "case_fake_header_and_cut_follow_the_options"),
    ("the fake does not cut at 256 characters", "text = text[:256]", "text = text", "case_fake_header_and_cut_follow_the_options"),
    ("the fake reads any -y value other than 0 as no -y, so -y 5 -W is not refused", 'y = option_value(args, "y")', 'y = "0" if option_value(args, "y") == "0" else None', "case_fake_refuses_what_sqlcmd_refuses"),
    ("the fake takes a -y value other than 0 without -W", 'if y not in (None, "0"):', "if False:", "case_fake_refuses_a_y_value_it_does_not_model"),
    ("the fake refuses a -y value other than 0 with exit code 0", 'is not modeled by the fake.\\n")\n        return 2', 'is not modeled by the fake.\\n")\n        return 0', "case_fake_refuses_a_y_value_it_does_not_model"),
    ("the fake reads any -y value as -y 0, so -y 5 -h -1 gets the -h refusal", 'unlimited = y == "0"', "unlimited = y is not None", "case_fake_refuses_a_y_value_it_does_not_model"),
    ("the fake does not record the SQLCMD variables of a call", 'sorted(name.upper() for name in os.environ if name.upper().startswith("SQLCMD"))', "[]", "case_sqlcmd_does_not_see_its_variables"),
]

# Each plant of host.py is (what, name in host.py, replacement, case).
HOST_DEFECTS = [
    ("only SQLCMDPASSWORD is taken out of the environment of the test process", "step_environment", step_environment_without_only_the_password, "case_host_drops_the_sqlcmd_variables_of_the_test_process"),
    ("the environment of the test process is passed on as it is", "step_environment", dict, "case_host_drops_the_sqlcmd_variables_of_the_test_process"),
]


class CaseTests(unittest.TestCase):
    def test_every_case_passes(self):
        for name in CASES:
            with self.subTest(case=name):
                self.assertEqual(globals()[name](), [])

    def test_the_case_count_is_pinned(self):
        self.assertEqual(len(CASES), 87, CASES)

    def test_the_script_parses_as_python_3_10(self):
        for path in (SCRIPT, os.path.join(HERE, "fake_sqlcmd.py"), os.path.join(HERE, "fake_alarm.py"), os.path.join(HERE, "host.py")):
            with open(path, encoding="utf-8") as handle:
                ast.parse(handle.read(), feature_version=(3, 10))


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 145)
        self.assertEqual(len(FAKE_DEFECTS), 20)
        self.assertEqual(len(HOST_DEFECTS), 2)

    def test_every_defect_names_a_case(self):
        for description, target, replacement, case in DEFECTS:
            with self.subTest(defect=description):
                self.assertIn(case, CASES)
                self.assertTrue(hasattr(run_alarm, target), target)

    def test_each_planted_defect_fails_its_case(self):
        for description, target, replacement, case in DEFECTS:
            if os.name == "nt" and (case in POSIX_ONLY_CASES or (target == "posix_reason" and case not in PORTABLE_POSIX_CASES)):
                continue
            if os.name != "nt" and case in WINDOWS_ONLY_CASES:
                continue
            with self.subTest(defect=description):
                with mock.patch.object(run_alarm, target, replacement):
                    found = globals()[case]()
                self.assertTrue(found, f"the planted defect '{description}' passed {case}")

    def test_each_planted_defect_of_the_host_fails_its_case(self):
        for description, target, replacement, case in HOST_DEFECTS:
            with self.subTest(defect=description):
                self.assertIn(case, CASES)
                with mock.patch.object(host_module, target, replacement):
                    found = globals()[case]()
                self.assertTrue(found, f"the planted defect '{description}' passed {case}")

    def test_each_planted_defect_of_the_fake_fails_its_case(self):
        with open(FAKE_SQLCMD, encoding="utf-8") as handle:
            original = handle.read()
        with tempfile.TemporaryDirectory() as folder:
            for number, (description, old, new, case) in enumerate(FAKE_DEFECTS):
                with self.subTest(defect=description):
                    self.assertIn(case, CASES)
                    self.assertEqual(original.count(old), 1, old)
                    planted = os.path.join(folder, f"fake_sqlcmd_{number}.py")
                    with open(planted, "w", encoding="utf-8", newline="") as handle:
                        handle.write(original.replace(old, new))
                    with mock.patch.object(sys.modules[__name__], "FAKE_UNDER_TEST", planted):
                        found = globals()[case]()
                    self.assertTrue(found, f"the planted defect '{description}' passed {case}")


INSTALL = os.path.join(os.path.dirname(HERE), "install_missed_run_alarm.sql")
LIVE_TEST = os.path.join(HERE, "proxy_check_test.sql")
STOPS_TEST = os.path.join(HERE, "install_stops_test.sql")
# Each answer of the check batch in the proxy part of the install script. The names are
# never NULL after a good check, except right_names, which is NULL when no right is counted.
ANSWERS = ("@is_sysadmin", "@has_control", "@other_roles", "@other_rights", "@right_names", "@impersonable", "@alterable_roles")
ANSWERS_WITH_NULL_STOP = tuple(name for name in ANSWERS if name != "@right_names")
STOP_CONDITIONS = ("@other_roles > 0", "@has_control = 1", "@other_rights > 0", "@impersonable > 0", "@alterable_roles > 0")
# The text of the check batch, its parameter list and the decision are in the live test too.
# Each plant is (what, file, old text, new text), in the text with its white space made single.
INSTALL_PLANTS = [
    ("the stop test leaves out @other_roles", "install", "IF @other_roles > 0 OR", "IF 1 = 0 OR"),
    ("the stop test leaves out @has_control", "install", "OR @has_control = 1", "OR 1 = 0"),
    ("the NULL test leaves out @is_sysadmin", "install", "IF @is_sysadmin IS NULL OR", "IF 1 = 0 OR"),
    ("the NULL test leaves out @has_control", "install", "OR @has_control IS NULL", "OR 1 = 0"),
    ("the stop test leaves out @other_rights", "install", "OR @other_rights > 0", "OR 1 = 0"),
    ("the stop test leaves out @impersonable", "install", "OR @impersonable > 0", "OR 1 = 0"),
    ("the stop test leaves out @alterable_roles", "install", "OR @alterable_roles > 0", "OR 1 = 0"),
    ("the NULL test leaves out @other_roles", "install", "OR @other_roles IS NULL", "OR 1 = 0"),
    ("the NULL test leaves out @other_rights", "install", "OR @other_rights IS NULL", "OR 1 = 0"),
    ("the NULL test leaves out @impersonable", "install", "OR @impersonable IS NULL", "OR 1 = 0"),
    ("the NULL test leaves out @alterable_roles", "install", "OR @alterable_roles IS NULL", "OR 1 = 0"),
    # From the second review of PR 55 (finding F): @right_names is NULL for every account that holds no counted right, so a NULL test
    # that holds it stops every good account.
    ("the NULL test also stops on @right_names, so every good account stops", "install", "OR @alterable_roles IS NULL BEGIN",
     "OR @alterable_roles IS NULL OR @right_names IS NULL BEGIN"),
    ("@alterable_roles is not passed as OUTPUT", "install", "@alterable_roles = @alterable_roles OUTPUT", "@alterable_roles = @alterable_roles"),
    ("@right_names is not passed as OUTPUT", "install", "@right_names = @right_names OUTPUT", "@right_names = @right_names"),
    ("@right_names is not in the parameter list", "install", "@right_names nvarchar(max) OUTPUT, ", ""),
    ("the text of 50110 leaves out the names", "install", "ISNULL(N' (' + @right_names + N')', N'')", "N''"),
    ("the rights of public are read on every class", "install", "WHERE sp.class = 100 AND", "WHERE"),
    ("the roles are not read for TAKE OWNERSHIP", "install", "OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''SERVER ROLE'', N''TAKE OWNERSHIP''), 1) = 1", "OR 1 = 0"),
    ("the roles are read for another right", "install", "N''SERVER ROLE'', N''ALTER''), 1) = 1", "N''SERVER ROLE'', N''VIEW DEFINITION''), 1) = 1"),
    ("the live test checks fixed roles too", "live", "r.is_fixed_role = 0", "r.is_fixed_role = 1"),
    # From field-1's review of PR 70 (#72, plant Q5): the NULL test is the first IF before a THROW 50112, so a second one after it, on
    # @right_names, which is NULL for every good account, stops every good account and the compare of the first one does not see it.
    ("a second NULL test after the first one stops on @right_names, so every good account stops", "install",
     "THROW 50112, N'A check of the account returned no answer.', 1; END; END TRY",
     "THROW 50112, N'A check of the account returned no answer.', 1; END; IF @right_names IS NULL BEGIN THROW 50112, N'No names.', 1; END; END TRY"),
    ("the live test decides without @alterable_roles", "live", "OR @alterable_roles > 0 THEN 1", "THEN 1"),
    # From the first review of PR 31 (round 1, F4 and F5). The first four lose QUOTENAME, one at each call, the next two lose ISNULL, the next
    # is the login ALTER of F5 (the account could reset the password of that login), then the CATCH pieces and the password variable.
    ("the name of the IMPERSONATE call is not quoted", "install", "HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''IMPERSONATE'')", "HAS_PERMS_BY_NAME(p.name, N''LOGIN'', N''IMPERSONATE'')"),
    ("the name of the login ALTER call is not quoted", "install", "HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''ALTER'')", "HAS_PERMS_BY_NAME(p.name, N''LOGIN'', N''ALTER'')"),
    ("the name of the role ALTER call is not quoted", "install", "HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''SERVER ROLE'', N''ALTER'')", "HAS_PERMS_BY_NAME(r.name, N''SERVER ROLE'', N''ALTER'')"),
    ("the name of the TAKE OWNERSHIP call is not quoted", "install", "HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''SERVER ROLE'', N''TAKE OWNERSHIP'')", "HAS_PERMS_BY_NAME(r.name, N''SERVER ROLE'', N''TAKE OWNERSHIP'')"),
    ("a call that gives no answer for IMPERSONATE does not count", "install", "ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''IMPERSONATE''), 1) = 1", "HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''IMPERSONATE'') = 1"),
    ("a call that gives no answer for the login ALTER does not count", "install", "ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''ALTER''), 1) = 1", "HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''ALTER'') = 1"),
    ("the logins are not read for ALTER", "install", "OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''ALTER''), 1) = 1", ""),
    ("the check batch does not revert in its own scope", "install", "BEGIN CATCH REVERT; THROW; END CATCH;", "BEGIN CATCH THROW; END CATCH;"),
    ("the CATCH of the proxy block is gone", "install", "END TRY BEGIN CATCH SELECT @caught_message = ERROR_MESSAGE();", "END TRY BEGIN CATCH THROW; END CATCH; BEGIN CATCH SELECT @caught_message = ERROR_MESSAGE();"),
    ("the revert loop of the CATCH has no cap", "install", "AND @revert_passes < 8 AND", "AND"),
    ("the revert loop goes on after a REVERT that raised", "install", "AND @revert_error IS NULL BEGIN", "BEGIN"),
    ("the revert loop never runs", "install", "WHILE SUSER_SNAME() <> ORIGINAL_LOGIN() AND @revert_passes < 8", "WHILE 1 = 0 AND @revert_passes < 8"),
    # From field-1's review of PR 31 at da1161a (the plants that passed the suite).
    ("the CATCH rethrows a fixed error", "install", "END CATCH; END; THROW; END CATCH;", "END CATCH; END; THROW 50000, N'x', 1; END CATCH;"),
    ("the login that this run made is never remembered", "install", "SELECT @made_login = 1;", "SELECT @made_login = 0;"),
    ("the drop does nothing", "install", "N'DROP LOGIN '", "N'SELECT 1 '"),
    ("the password is built into the batch that makes the login", "install", "N'CREATE LOGIN ' + QUOTENAME(@proxy_account) + N' FROM WINDOWS;'",
     "N'CREATE LOGIN ' + QUOTENAME(@proxy_account) + N' FROM WINDOWS;' + N'$(proxy_password)'"),
    ("the CATCH does not stop when the session is still not the original login", "install", "THROW 50113, @message, 1;", "PRINT @message;"),
    ("the CATCH drops the login whether or not this run made it", "install", "IF @made_login = 1 BEGIN SELECT @sql = N'DROP LOGIN '", "IF 1 = 1 BEGIN SELECT @sql = N'DROP LOGIN '"),
    ("the CATCH does not rethrow the error that was caught", "install", "END CATCH; END; THROW; END CATCH;", "END CATCH; END; END CATCH;"),
    ("a failed drop names no login", "install", "PRINT @message; END CATCH; END; THROW;", "END CATCH; END; THROW;"),
    ("a test of the password is back in front of the credential", "install", "BEGIN IF EXISTS ( SELECT 1/0 FROM sys.credentials AS c",
     "BEGIN IF N'$(proxy_password)' = N'' BEGIN THROW 50106, N'The password is empty.', 1; END; IF EXISTS ( SELECT 1/0 FROM sys.credentials AS c"),
    ("the new credential gets no password", "install", "CREATE CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'$(proxy_password)'",
     "CREATE CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'x'"),
    ("the changed credential gets no password", "install", "ALTER CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'$(proxy_password)'",
     "ALTER CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'x'"),
    # From field-1's review of PR 31, round 2 (Low 2): the CATCH of the REVERT loop, and the second message of 50113.
    ("the revert loop never keeps the error of REVERT", "install", "BEGIN CATCH SELECT @revert_error = ERROR_MESSAGE(); END CATCH;", "BEGIN CATCH SELECT @revert_error = NULL; END CATCH;"),
    ("the message of 50113 leaves out the error of REVERT", "install", "ISNULL(N' The error of REVERT: ' + @revert_error, N'')", "N''"),
    # The job, the schedule, the proxy login and the output path that the script must not take over or cut (the review wave of 12-09).
    ("the stop for a job of this name leaves out the owner", "install", "N'missed-run-alarm' AND ( j.owner_sid <> 0x01 OR j.start_step_id", "N'missed-run-alarm' AND ( j.start_step_id"),
    ("the stop for a job of this name leaves out the start step", "install", "N'missed-run-alarm' AND ( j.owner_sid <> 0x01 OR j.start_step_id <> 1 OR j.delete_level",
     "N'missed-run-alarm' AND ( j.owner_sid <> 0x01 OR j.delete_level"),
    ("the stop for a job of this name leaves out the delete level", "install", "OR j.delete_level <> 0 OR EXISTS ( SELECT 1/0 FROM msdb.dbo.sysjobsteps AS js WHERE js.job_id = j.job_id AND js.step_id <> 1 ) ) ) BEGIN THROW 50114",
     "OR EXISTS ( SELECT 1/0 FROM msdb.dbo.sysjobsteps AS js WHERE js.job_id = j.job_id AND js.step_id <> 1 ) ) ) BEGIN THROW 50114"),
    ("the stop for a job of this name leaves out the other steps", "install", "AND js.step_id <> 1 ) ) ) BEGIN THROW 50114", "AND js.step_id <> 99 ) ) ) BEGIN THROW 50114"),
    # Round 1 of PR 42 (findings 1 and 2): the stop is "a schedule of the name that the alarm job does not hold", with no test of the owner.
    ("the stop for a schedule of this name leaves out the test that the job holds it", "install",
     "AND NOT EXISTS ( SELECT 1/0 FROM msdb.dbo.sysjobschedules AS jsc JOIN msdb.dbo.sysjobs AS j ON j.job_id = jsc.job_id WHERE jsc.schedule_id = s.schedule_id AND j.name = N'missed-run-alarm' ) )",
     "AND 1 = 0 )"),
    ("the schedule that the job holds is not the schedule of this name", "install", "WHERE jsc.schedule_id = s.schedule_id AND j.name = N'missed-run-alarm'",
     "WHERE 1 = 1 AND j.name = N'missed-run-alarm'"),
    ("a schedule that any job holds passes the stop", "install", "WHERE jsc.schedule_id = s.schedule_id AND j.name = N'missed-run-alarm'",
     "WHERE jsc.schedule_id = s.schedule_id AND j.name <> N'x'"),
    ("the stop for a schedule of this name tests the owner again", "install", "WHERE s.name = N'missed-run-alarm hourly' AND NOT EXISTS",
     "WHERE s.name = N'missed-run-alarm hourly' AND s.owner_sid <> 0x01 AND s.owner_sid <> SUSER_SID() AND NOT EXISTS"),
    ("the id of an existing schedule is read from any schedule", "install", "WHERE s.name = @schedule_name ); IF @schedule_id IS NOT NULL", "WHERE 1 = 1 ); IF @schedule_id IS NOT NULL"),
    ("sp_add_schedule runs when the schedule exists", "install", "IF @schedule_id IS NULL BEGIN EXECUTE msdb.dbo.sp_add_schedule", "IF 1 = 1 BEGIN EXECUTE msdb.dbo.sp_add_schedule"),
    ("sp_add_schedule never runs", "install", "IF @schedule_id IS NULL BEGIN EXECUTE msdb.dbo.sp_add_schedule", "IF @schedule_id IS NOT NULL BEGIN EXECUTE msdb.dbo.sp_add_schedule"),
    ("the attach test does not look for the schedule", "install", "AND js.schedule_id = @schedule_id ) BEGIN EXECUTE msdb.dbo.sp_attach_schedule",
     "AND 1 = 1 ) BEGIN EXECUTE msdb.dbo.sp_attach_schedule"),
    ("the warning of a disabled job reads any job", "install", "WHERE j.job_id = @job_id AND j.enabled = 0 ) BEGIN RAISERROR", "WHERE 1 = 1 AND j.enabled = 0 ) BEGIN RAISERROR"),
    ("the warning of a disabled schedule reads any schedule", "install", "WHERE s.schedule_id = @schedule_id AND s.enabled = 0 ) BEGIN RAISERROR",
     "WHERE 1 = 1 AND s.enabled = 0 ) BEGIN RAISERROR"),
    ("the length of the output path is counted in characters", "install", "IF DATALENGTH(N'$(alarm_folder)\\state\\job-output.txt') / 2 > 200",
     "IF LEN(N'$(alarm_folder)\\state\\job-output.txt') > 200"),
    ("the length of the output path is counted in bytes", "install", "IF DATALENGTH(N'$(alarm_folder)\\state\\job-output.txt') / 2 > 200",
     "IF DATALENGTH(N'$(alarm_folder)\\state\\job-output.txt') > 200"),
    ("the stop for a schedule of this name leaves out the second schedule of that name", "install", "WHERE s.name = N'missed-run-alarm hourly' ) > 1 OR EXISTS",
     "WHERE s.name = N'missed-run-alarm hourly' ) > 99 OR EXISTS"),
    ("the stop for another schedule of the job is gone", "install", "AND s.name <> N'missed-run-alarm hourly' ) BEGIN THROW 50115", "AND s.name <> N'x' ) BEGIN THROW 50115"),
    ("the stop for a schedule of this name leaves out its owner", "install", "AND ISNULL(IS_SRVROLEMEMBER(N'sysadmin', SUSER_SNAME(s.owner_sid)), 0) <> 1 )",
     "AND ISNULL(IS_SRVROLEMEMBER(N'sysadmin', SUSER_SNAME(s.owner_sid)), 0) <> 5 )"),
    ("the stop for a disabled proxy login leaves out the disabled flag", "install", "AND sp.is_disabled = 1 )", "AND sp.is_disabled = 0 )"),
    ("the stop for a long alarm_folder is off by one", "install", "/ 2 > 200 BEGIN THROW 50117", "/ 2 > 201 BEGIN THROW 50117"),
    ("the schedule is attached by name", "install", "sp_attach_schedule @job_id = @job_id, @schedule_id = @schedule_id;",
     "sp_attach_schedule @job_name = @job_name, @schedule_id = @schedule_id;"),
    ("the id of a new schedule is not taken from sp_add_schedule", "install", "@schedule_id = @schedule_id OUTPUT", "@schedule_id = @schedule_id"),
    # Round 2 of PR 42 (low 3): the id is set again before the attach test, and a login is enabled before the 50116 test.
    ("the id of a new schedule is set again as the newest schedule of any name", "install", "@schedule_id = @schedule_id OUTPUT; END; IF NOT EXISTS",
     "@schedule_id = @schedule_id OUTPUT; END; SET @schedule_id = ( SELECT TOP (1) s.schedule_id FROM msdb.dbo.sysschedules AS s ORDER BY s.schedule_id DESC ); IF NOT EXISTS"),
    ("a login is enabled with a static ALTER LOGIN", "install", "IF @proxy_account NOT IN (N'none', N'remove') BEGIN IF DATABASE_PRINCIPAL_ID(",
     "IF @proxy_account NOT IN (N'none', N'remove') BEGIN ALTER LOGIN [x] ENABLE; IF DATABASE_PRINCIPAL_ID("),
    ("a login is enabled with a lower case ALTER LOGIN in a string that is run", "install", "IF @proxy_account NOT IN (N'none', N'remove') BEGIN IF DATABASE_PRINCIPAL_ID(",
     "IF @proxy_account NOT IN (N'none', N'remove') BEGIN EXECUTE sys.sp_executesql N'alter\tlogin [x] enable'; IF DATABASE_PRINCIPAL_ID("),
    ("the last row has no schedule_enabled", "install", ", schedule_enabled = s.enabled", ""),
    ("a disabled job is not warned about", "install", "j.enabled = 0 ) BEGIN RAISERROR(N'Warning: the job", "j.enabled = 5 ) BEGIN RAISERROR(N'Warning: the job"),
    ("a disabled schedule is not warned about", "install", "s.enabled = 0 ) BEGIN RAISERROR(N'Warning: the schedule", "s.enabled = 5 ) BEGIN RAISERROR(N'Warning: the schedule"),
]


# The SET lines of #68 are read in the raw text, not the single-spaced one: a comment and a batch end have to be told apart from a line.
# Each plant is (what, file, change), and the change turns the raw text of that file into the planted one. S1 to S4 are from field-1's
# review of PR 70 (#72). The option is OFF where the script sets it ON, and ON only where it does not count: in a last batch (a GO and
# the line after the whole script), or in a comment or a string that comes after the OFF, so that a reader that takes it for code finds
# ON as the last SET (field-1's and field-2's reviews of PR 81, #79).
def off_at_the_top(text, option):
    assert text.count(f"SET {option} ON;") == 1, option
    return text.replace(f"SET {option} ON;", f"SET {option} OFF;")


def on_in_a_last_batch(option):
    return lambda text: off_at_the_top(text, option) + f"\nGO\nSET {option} ON;\n"


def off_then(option, fake):
    # The fake ON goes after the real OFF, so that only a reader that takes it for code finds ON as the last SET. Put in front of the OFF,
    # it would leave the OFF as the last SET whatever the reader does with the fake (field-2's review of PR 81, #79).
    def change(text):
        assert text.count(f"SET {option} ON;") == 1, option
        return text.replace(f"SET {option} ON;", f"SET {option} OFF;\n" + fake.format(option=option))
    return change


def on_in_a_block_comment(option):
    return off_then(option, "/* SET {option} ON; */\n")


def on_in_a_line_comment(option):
    return off_then(option, "-- SET {option} ON;\n")


def on_in_a_nested_comment(option):
    # A reader that ends a comment at the first */ reads the ON line after it as code. SQL Server ends the comment at the second one.
    return off_then(option, "/*\n/*\n*/\nSET {option} ON;\n*/\n")


def off_after_the_on_line(option):
    def change(text):
        assert text.count(f"SET {option} ON;") == 1, option
        return text.replace(f"SET {option} ON;", f"SET {option} ON;\nSET {option} OFF;")
    return change


def off_after_the_first_go(option):
    def change(text):
        batches = re.split(r"(^[ \t]*GO[ \t]*$)", text, maxsplit=1, flags=re.M | re.I)
        assert len(batches) == 3, "the script has no GO"
        return batches[0] + batches[1] + f"\nSET {option} OFF;" + batches[2]
    return change


def on_in_a_string(option):
    return off_then(option, "DECLARE @text nvarchar(max) = N'\nSET {option} ON;\n';\n")


def on_in_a_string_with_a_doubled_quote(option):
    # The doubled quote does not end the string, so the ON line is still inside it.
    return off_then(option, "DECLARE @text nvarchar(max) = N'it''s\nSET {option} ON;\n';\n")


def off_before_the_check_call(option, call):
    # An OFF between the first call and the call that is given the check batch. A reader that cuts at the first call does not see it.
    def change(text):
        planted, count = re.subn(call, lambda m: f"SET {option} OFF;\n" + m.group(0), text, count=1)
        assert count == 1, call
        return planted
    return change


# Each form of an OFF that SQL Server reads and a read of the SET at the start of a line does not (field-2's review of PR 81, #79).
# The form goes after the ON line, so only a reader that sees it finds OFF as the last SET.
OFF_FORMS = [
    ("two spaces", "SET  {option}  OFF;"),
    ("a tab", "SET\t{option}\tOFF;"),
    ("a line break", "SET\n{option}\nOFF;"),
    ("no semicolon", "SET {option} OFF"),
    ("a space before the semicolon", "SET {option} OFF ;"),
    ("after another statement on the same line", "SELECT 1; SET {option} OFF;"),
    ("in a list", "SET {other}, {option} OFF;"),
    ("after an IF", "IF 1 = 1 SET {option} OFF;"),
    # A name in brackets or double quotes holds a quote or a -- that is not a string or a comment (field-1's finding 5).
    ("a bracketed name with a quote in front of it", "SELECT [a'b];\nSET {option} OFF;\nSELECT [c'd];"),
    ("a bracketed name with two dashes in front of it", "SELECT [a--b]; SET {option} OFF;"),
    ("a bracketed name with a doubled closing bracket and two dashes in front of it", "SELECT [a]]--b]; SET {option} OFF;"),
    ("a double-quoted name with a quote in front of it", "SELECT \"a'b\";\nSET {option} OFF;\nSELECT \"c'd\";"),
    ("a double-quoted name with two dashes in front of it", "SELECT \"a--b\"; SET {option} OFF;"),
    # A lowercase set is read as SQL Server reads it (field-1's finding 2 on PR 81, #94).
    ("a lowercase set", "set {option} off;"),
    # ANSI_DEFAULTS sets both options, ON and OFF alike. Measured on the lab SQL Server 2022: after SET ANSI_DEFAULTS ON; SET ANSI_DEFAULTS OFF;
    # SESSIONPROPERTY reads ANSI_NULLS and QUOTED_IDENTIFIER as 0 (field-2's review of PR 81, #98).
    ("ANSI_DEFAULTS, which sets both", "SET ANSI_DEFAULTS OFF;"),
    # SQL Server reads a block comment as a space between two words (field-2's finding 1 on PR 95, #107).
    ("a block comment between the words", "SET {option}/**/OFF;"),
]


def off_in_a_form(option, form):
    other = "ANSI_NULLS" if option == "QUOTED_IDENTIFIER" else "QUOTED_IDENTIFIER"
    def change(text):
        assert text.count(f"SET {option} ON;") == 1, option
        return text.replace(f"SET {option} ON;", f"SET {option} ON;\n" + form.format(option=option, other=other) + "\n")
    return change


SET_PLANTS = [
    ("the install script does not set QUOTED_IDENTIFIER ON", "install", lambda text: off_at_the_top(text, "QUOTED_IDENTIFIER")),
    ("the install script does not set ANSI_NULLS ON", "install", lambda text: off_at_the_top(text, "ANSI_NULLS")),
    ("the live test does not set QUOTED_IDENTIFIER ON", "live", lambda text: off_at_the_top(text, "QUOTED_IDENTIFIER")),
    ("the live test does not set ANSI_NULLS ON", "live", lambda text: off_at_the_top(text, "ANSI_NULLS")),
    ("S1 the live test sets QUOTED_IDENTIFIER OFF at the top and ON in a last batch", "live", on_in_a_last_batch("QUOTED_IDENTIFIER")),
    ("S2 the live test sets QUOTED_IDENTIFIER OFF and then ON only in a block comment", "live", on_in_a_block_comment("QUOTED_IDENTIFIER")),
    ("S3 the install script sets QUOTED_IDENTIFIER OFF at the top and ON in a last batch", "install", on_in_a_last_batch("QUOTED_IDENTIFIER")),
    ("S4 the install script sets QUOTED_IDENTIFIER OFF and then ON only in a block comment", "install", on_in_a_block_comment("QUOTED_IDENTIFIER")),
    ("S5 the live test sets QUOTED_IDENTIFIER OFF and then ON only in a line comment", "live", on_in_a_line_comment("QUOTED_IDENTIFIER")),
    ("S6 the install script sets ANSI_NULLS OFF and then ON only in a line comment", "install", on_in_a_line_comment("ANSI_NULLS")),
    # From field-2's review of PR 77 (#79): SQL Server nests block comments and keeps a SET option across GO, so ON has to be the last
    # SET of the option in front of the call that runs the check batch.
    ("T1 the install script sets QUOTED_IDENTIFIER OFF and then ON inside a nested block comment", "install", on_in_a_nested_comment("QUOTED_IDENTIFIER")),
    ("T1 the live test sets ANSI_NULLS OFF and then ON inside a nested block comment", "live", on_in_a_nested_comment("ANSI_NULLS")),
    ("T2 the install script sets QUOTED_IDENTIFIER OFF again after the ON line, in the same batch", "install", off_after_the_on_line("QUOTED_IDENTIFIER")),
    ("T2 the live test sets ANSI_NULLS OFF again after the ON line, in the same batch", "live", off_after_the_on_line("ANSI_NULLS")),
    ("T3 the install script sets QUOTED_IDENTIFIER OFF as the first line after the first GO", "install", off_after_the_first_go("QUOTED_IDENTIFIER")),
    ("T3 the install script sets ANSI_NULLS OFF as the first line after the first GO", "install", off_after_the_first_go("ANSI_NULLS")),
    ("T5 the live test sets QUOTED_IDENTIFIER OFF and then ON only inside a string that spans lines", "live", on_in_a_string("QUOTED_IDENTIFIER")),
    ("T5 the install script sets ANSI_NULLS OFF and then ON only inside a string that spans lines", "install", on_in_a_string("ANSI_NULLS")),
    # From field-2's review of PR 81 (#79). The fake ON is after the OFF, and an OFF sits between the first call and the check call.
    ("T7 the live test sets ANSI_NULLS OFF and then ON only in a line comment", "live", on_in_a_line_comment("ANSI_NULLS")),
    ("T9 the install script sets QUOTED_IDENTIFIER OFF and then ON only inside a string with a doubled quote", "install",
     on_in_a_string_with_a_doubled_quote("QUOTED_IDENTIFIER")),
    ("T9 the live test sets ANSI_NULLS OFF and then ON only inside a string with a doubled quote", "live", on_in_a_string_with_a_doubled_quote("ANSI_NULLS")),
    ("T8 the install script sets QUOTED_IDENTIFIER OFF between the first sp_executesql and the check call", "install",
     off_before_the_check_call("QUOTED_IDENTIFIER", r"EXECUTE master\.sys\.sp_executesql")),
    ("T8 the live test sets ANSI_NULLS OFF between the first master.sys.sp_executesql and the check call", "live",
     off_before_the_check_call("ANSI_NULLS", r"EXECUTE master\.sys\.sp_executesql\s+@check_sql")),
    # From field-1's review of PR 81 (#94). The fake ON is after the OFF and is not a session SET: it is in a name, or it sets a database option.
    ("N1 the install script sets QUOTED_IDENTIFIER OFF and then ON only in a bracketed name", "install",
     off_then("QUOTED_IDENTIFIER", "SELECT 1 AS [SET {option} ON];\n")),
    ("N1 the live test sets ANSI_NULLS OFF and then ON only in a bracketed name", "live", off_then("ANSI_NULLS", "SELECT 1 AS [SET {option} ON];\n")),
    ("N2 the install script sets ANSI_NULLS OFF and then ON only in a double-quoted name", "install",
     off_then("ANSI_NULLS", 'SELECT 1 AS "SET {option} ON";\n')),
    ("N2 the live test sets QUOTED_IDENTIFIER OFF and then ON only in a double-quoted name", "live",
     off_then("QUOTED_IDENTIFIER", 'SELECT 1 AS "SET {option} ON";\n')),
    ("N3 the install script sets QUOTED_IDENTIFIER OFF and then ON only as a database option", "install",
     off_then("QUOTED_IDENTIFIER", "ALTER DATABASE CURRENT SET {option} ON;\n")),
    ("N3 the live test sets ANSI_NULLS OFF and then ON only as a database option", "live",
     off_then("ANSI_NULLS", "ALTER DATABASE CURRENT SET {option} ON;\n")),
    # A double-quoted name is closed by a double quote. Closed by a bracket, it would swallow the comment mark and read the ON in the comment.
    ("N4 the install script sets ANSI_NULLS OFF and then ON only in a line comment after a double-quoted name", "install",
     off_then("ANSI_NULLS", 'SELECT "a" -- SET {option} ON;\n')),
    ("N4 the live test sets QUOTED_IDENTIFIER OFF and then ON only in a line comment after a double-quoted name", "live",
     off_then("QUOTED_IDENTIFIER", 'SELECT "a" -- SET {option} ON;\n')),
    # From field-2's review of PR 95 (#107). A name without brackets can hold $, # and @, and the skip reads a lowercase ALTER DATABASE.
    ("N5 the install script sets QUOTED_IDENTIFIER OFF and then ON only as a database option, in lowercase, of a name with a $", "install",
     off_then("QUOTED_IDENTIFIER", "alter database a$b set {option} on;\n")),
    ("N5 the live test sets ANSI_NULLS OFF and then ON only as a database option, in lowercase, of a name with a $", "live",
     off_then("ANSI_NULLS", "alter database a$b set {option} on;\n")),
    # A SET after @, # or $ is part of a name, not the word.
    ("N6 the install script sets ANSI_NULLS OFF and then joins a table variable named @SET with an alias named like the option", "install",
     off_then("ANSI_NULLS", "DECLARE @SET TABLE (x int);\nSELECT s.x FROM @SET AS s JOIN @SET {option} ON {option}.x = s.x;\n")),
    ("N6 the live test sets QUOTED_IDENTIFIER OFF and then joins a table variable named @SET with an alias named like the option", "live",
     off_then("QUOTED_IDENTIFIER", "DECLARE @SET TABLE (x int);\nSELECT s.x FROM @SET AS s JOIN @SET {option} ON {option}.x = s.x;\n")),
    # SQL Server reads a block comment as a space, so a comment between ALTER and DATABASE does not hide the skip.
    ("N7 the install script sets ANSI_NULLS OFF and then ON only as a database option with a block comment between ALTER and DATABASE", "install",
     off_then("ANSI_NULLS", "ALTER/* c */DATABASE CURRENT SET {option} ON;\n")),
    ("N7 the live test sets QUOTED_IDENTIFIER OFF and then ON only as a database option with a block comment between ALTER and DATABASE", "live",
     off_then("QUOTED_IDENTIFIER", "ALTER/* c */DATABASE CURRENT SET {option} ON;\n")),
] + [
    (f"U1 the {script} sets {option} OFF after the ON line with {what}", where, off_in_a_form(option, form))
    for what, form in OFF_FORMS
    for script, where, option in (("install script", "install", "QUOTED_IDENTIFIER"), ("live test", "live", "ANSI_NULLS"))
]


def code_only(text, keep_strings=False, keep_names=True):
    """The text with the nested block comments and the -- comments taken out, and the quoted strings emptied unless keep_strings is set,
    as SQL Server reads it (#79). One pass takes all three, so a /* inside a -- comment, a -- inside a string and a /* inside a string are
    each read as part of what holds them. A block comment ends at the */ that matches its own /*. A name in [brackets] or "double quotes"
    is kept as it is, so a quote or two dashes in it start no string and no comment. With keep_names unset the contents of a closed name
    are taken out and its delimiters stay, so a SET inside a name is not read as a SET (#94). A block comment is read as one space, as SQL Server
    reads it, so SET ANSI_NULLS/**/OFF is not SET ANSI_NULLSOFF (#107)."""
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
        elif text[i] == "'":
            j = i + 1
            while j < n and not (text[j] == "'" and not text.startswith("''", j)):
                j += 2 if text.startswith("''", j) else 1
            out.append(text[i:j + 1] if keep_strings else "''")
            i = j + 1
        elif text[i] in "[\"":
            close = "]" if text[i] == "[" else '"'
            j = i + 1
            while j < n and not (text[j] == close and not text.startswith(close * 2, j)):
                j += 2 if text.startswith(close * 2, j) else 1
            out.append(text[i:j + 1] if keep_names or j >= n else text[i] + close)
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def single_spaced_text(text):
    """The script without its comments, on one line with single spaces. The strings stay, because the check batch is one."""
    return " ".join(code_only(text, keep_strings=True).split())


def single_spaced(path):
    with open(path, encoding="utf-8") as handle:
        return single_spaced_text(handle.read())


def raw_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# The call that runs the check batch in each script. The first sp_executesql of the install script creates the login and the first one of
# the live test is its cleanup, so the cut is the call that is given the check batch, not the first call (#79).
CHECK_CALLS = {
    "install script": r"master\.sys\.sp_executesql",
    "live test": r"sp_executesql\s+@check_sql\b",
}


def last_set(head, option):
    """ON or OFF from the last SET of the option in the head, or None. Every SET counts, whatever is in front of it or between its words,
    and a list (SET ANSI_NULLS, QUOTED_IDENTIFIER OFF;) sets each option in it (field-2's review of PR 81, #79). ANSI_DEFAULTS sets seven
    options, ON or OFF: these two, five more and not ARITHABORT. set_problems asks only for these two, so it counts only for them (#107).
    The head is read with the
    contents of the names emptied (code_only with keep_names unset), and a SET that directly follows ALTER DATABASE and one name is a
    database option, not a session SET, so it is not read (field-1's finding 1 on PR 81, #94)."""
    last = None
    for found in re.finditer(r"(?<![\w@#$])SET\s+((?:\w+\s*,\s*)*\w+)\s+(ON|OFF)\b", head, flags=re.I):
        if re.search(r"\bALTER\s+DATABASE\s+(?:[\w@#$]+|\[\]|\"\")\s*$", head[:found.start()], flags=re.I):
            continue
        names = [name.strip().upper() for name in found.group(1).split(",")]
        if option in names or ("ANSI_DEFAULTS" in names and option in ("ANSI_NULLS", "QUOTED_IDENTIFIER")):
            last = found.group(2).upper()
    return last


def set_problems(install, live):
    """The SET lines the check batch needs, in the raw text of the install script and the live test. sqlcmd 18 starts with both OFF, a SET
    option holds across GO, and a SET in a comment or a string is not one. So the last SET of each option in front of the call that runs
    the check batch has to be ON (#68, #72, #79)."""
    problems = []
    for script, text in (("install script", install), ("live test", live)):
        code = code_only(text, keep_names=False)
        call = re.search(CHECK_CALLS[script], code)
        if not call:
            problems.append(f"the call that runs the check batch is not in the {script}")
            continue
        head = code[:call.start()]
        for option in ("QUOTED_IDENTIFIER", "ANSI_NULLS"):
            if last_set(head, option) != "ON":
                problems.append(f"the {script} does not leave {option} ON for the check batch, and it needs it (sqlcmd 18 starts with it OFF)")
    return problems


def throw_problems(install):
    """The count of THROW 50112 in the code of the install script, as a list of problems. Both real throws, the NULL test and the rethrow of
    the CATCH, are statements of the script itself and not inside the check-batch string, so the count reads the text without comments and
    without strings. A THROW 50112 in a comment or in any string does not run in the script, so it does not count (#79, field-1's finding 6
    on PR 81)."""
    # The one NULL test and the rethrow of the CATCH are the only two. A second one after the NULL test is not seen by the compare of
    # install_problems (Q5).
    if code_only(install).count("THROW 50112,") != 2:
        return ["the install script holds another THROW 50112, than the NULL test and the rethrow of the CATCH"]
    return []


def install_problems(install, live):
    """What is wrong with the wiring of the proxy rights check, in the single-spaced text of the install script and the live test."""
    problems = []
    check = re.search(r"@sql = N'( DECLARE @counted TABLE.*? END CATCH; )';", install)
    parameters = re.search(r"N'(@account sysname[^']*)'", install)
    copy = re.search(r"@check_sql nvarchar\(max\) = N'( DECLARE @counted TABLE.*? END CATCH; )',", live)
    if not check or not parameters:
        return ["the check batch or its parameter list is not in the install script"]
    if not copy:
        return ["the check batch is not in the live test"]
    for name in ANSWERS:
        if f"{name} = {name} OUTPUT" not in install:
            problems.append(f"{name} does not come back as an OUTPUT")
        if f"{name} " not in parameters.group(1) or f"{name} " not in copy.group(1):
            problems.append(f"{name} is not set in the check batch")
    for name in ANSWERS_WITH_NULL_STOP:
        if not re.search(rf"IF @is_sysadmin IS NULL (?:OR @\w+ IS NULL )*OR {re.escape(name)} IS NULL (?:OR @\w+ IS NULL )*BEGIN THROW 50112,", install) and name != "@is_sysadmin":
            problems.append(f"a NULL {name} does not stop with 50112")
    if not re.search(r"IF @is_sysadmin IS NULL (?:OR @\w+ IS NULL )*BEGIN THROW 50112,", install):
        problems.append("a NULL @is_sysadmin does not stop with 50112")
    nulls = re.search(r"IF (@\w+ IS NULL(?: OR @\w+ IS NULL)*) BEGIN THROW 50112,", install)
    if not nulls or nulls.group(1).split(" OR ") != [f"{name} IS NULL" for name in ANSWERS_WITH_NULL_STOP]:
        problems.append("the NULL test of 50112 is not the list of the answers that are never NULL")
    problems.extend(throw_problems(install))
    stop = re.search(r"IF (@other_roles > 0(?: OR @\w+ [>=]+ \d)*) BEGIN SELECT @message =", install)
    if not stop:
        problems.append("the stop test of 50110 is not in front of the message")
    else:
        for condition in STOP_CONDITIONS:
            if condition not in stop.group(1):
                problems.append(f"{condition} does not stop with 50110")
        if f"CASE WHEN {stop.group(1)} THEN 1" not in live:
            problems.append("the live test decides with another test than the install script")
    if "THROW 50110, @message, 1;" not in install:
        problems.append("50110 does not carry the message with the names")
    # The message that 50110 carries is the last SELECT @message before its THROW (the stop for a disabled login has one above it).
    if "@right_names" not in install.split("THROW 50110", 1)[0].rsplit("SELECT @message =", 1)[-1]:
        problems.append("the text of 50110 does not hold the names of the rights")
    if "FOR XML PATH(N''''), TYPE" not in install:
        problems.append("the names of the rights are not built with FOR XML PATH")
    if "N''SERVER ROLE'', N''ALTER''), 1) = 1" not in check.group(1):
        problems.append("the user-defined server roles are not read for ALTER")
    if "N''SERVER ROLE'', N''TAKE OWNERSHIP''), 1) = 1" not in check.group(1):
        problems.append("the user-defined server roles are not read for TAKE OWNERSHIP")
    if "sp.class = 100" not in check.group(1):
        problems.append("the rights of public are not read on the server class")
    if copy.group(1) != check.group(1):
        problems.append("the check batch of the live test is not the one of the install script")
    if parameters.group(1) not in live:
        problems.append("the parameter list of the live test is not the one of the install script")
    problems.extend(round_one_problems(install, check.group(1)))
    problems.extend(job_problems(install))
    return problems


# The four calls of HAS_PERMS_BY_NAME that read a name from sys.server_principals: the column, the class, the right. The name goes in through
# QUOTENAME, so a dot in it is not read as the separator of a multi-part name, and a call that gives no answer counts as a right (ISNULL, 1).
NAME_CALLS = (("p.name", "LOGIN", "IMPERSONATE"), ("p.name", "LOGIN", "ALTER"), ("r.name", "SERVER ROLE", "ALTER"), ("r.name", "SERVER ROLE", "TAKE OWNERSHIP"))
# The catch of the proxy block, in three pieces: the revert with its cap, the drop of a login that this run made, and the rethrow.
CATCH_REVERT = re.compile(
    r"END TRY BEGIN CATCH SELECT @caught_message = ERROR_MESSAGE\(\); WHILE SUSER_SNAME\(\) <> ORIGINAL_LOGIN\(\) AND @revert_passes < 8 AND @revert_error IS NULL BEGIN "
    # The CATCH of the REVERT and the message of 50113 are matched as written, with no wildcard over them: a loop that never keeps the REVERT
    # error (@revert_error = NULL), or a message that leaves it out, would otherwise pass (field-1's finding Low 2 on PR 31, round 2).
    r"SELECT @revert_passes = @revert_passes \+ 1; BEGIN TRY REVERT; END TRY BEGIN CATCH SELECT @revert_error = ERROR_MESSAGE\(\); END CATCH; END; "
    r"IF SUSER_SNAME\(\) <> ORIGINAL_LOGIN\(\) BEGIN SELECT @message = N'The script could not stop running as ' \+ ISNULL\(SUSER_SNAME\(\), N'NULL'\) \+ "
    r"N'[^']*' \+ ISNULL\(@caught_message, N'NULL'\) \+ ISNULL\(N' The error of REVERT: ' \+ @revert_error, N''\); THROW 50113, @message, 1; END; ")
CATCH_DROP = re.compile(
    r"IF @made_login = 1 BEGIN SELECT @sql = N'DROP LOGIN ' \+ QUOTENAME\(@proxy_account\) \+ N';'; BEGIN TRY EXECUTE sys\.sp_executesql @sql; "
    r"END TRY BEGIN CATCH SELECT @message = N'The login ' \+ QUOTENAME\(@proxy_account\) \+ N'[^']*'; PRINT @message; END CATCH; END; THROW; END CATCH;")


def round_one_problems(install, check):
    """The checks that the first review of PR 31 asked for, in the single-spaced text of the install script and of its check batch."""
    problems = []
    for column, kind, right in NAME_CALLS:
        call = f"HAS_PERMS_BY_NAME(QUOTENAME({column}), N''{kind}'', N''{right}'')"
        if call not in check:
            problems.append(f"the name {column} is not quoted with QUOTENAME for {right} on {kind}, or the call is not there")
        elif f"ISNULL({call}, 1) = 1" not in check:
            problems.append(f"{right} on {kind} is not ISNULL(..., 1) = 1, so a check that gives no answer does not count as a right")
    if not check.endswith("BEGIN CATCH REVERT; THROW; END CATCH; "):
        problems.append("the check batch does not revert and rethrow in its own scope when an error comes after EXECUTE AS")
    if not CATCH_REVERT.search(install):
        problems.append("the CATCH of the proxy block does not revert with a cap of 8 passes and stop when the session is not the original login")
    if not re.search(r"FROM WINDOWS;'; EXECUTE sys\.sp_executesql @sql; SELECT @made_login = 1; END;", install):
        problems.append("the login that this run makes is not remembered in @made_login, so the CATCH never drops it")
    if not CATCH_DROP.search(install):
        problems.append("the CATCH of the proxy block does not drop a login made by this run, name it when the drop fails, and rethrow")
    if install.count("$(proxy_password)") != 2 or install.count("SECRET = N'$(proxy_password)'") != 2:
        problems.append("the password variable is not in the code exactly twice, both as SECRET = N'<variable>'")
    return problems


JOB_STOP = (
    r"IF EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysjobs AS j WHERE j\.name = N'missed-run-alarm' AND \( j\.owner_sid <> 0x01 OR j\.start_step_id <> 1 "
    r"OR j\.delete_level <> 0 OR EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysjobsteps AS js WHERE js\.job_id = j\.job_id AND js\.step_id <> 1 \) \) \) "
    r"BEGIN THROW 50114,")
SCHEDULE_STOP = (
    # A schedule of the name that is not attached to the alarm job stops, and so does one whose owner is not a member of sysadmin: sp_add_schedule
    # gives a new schedule to the login that ran the script, so a rerun by another sysadmin passes, and an older version of the script attached
    # a schedule without looking at its owner.
    r"IF EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysschedules AS s WHERE s\.name = N'missed-run-alarm hourly' AND NOT EXISTS \( SELECT 1/0 "
    r"FROM msdb\.dbo\.sysjobschedules AS jsc JOIN msdb\.dbo\.sysjobs AS j ON j\.job_id = jsc\.job_id WHERE jsc\.schedule_id = s\.schedule_id "
    r"AND j\.name = N'missed-run-alarm' \) \) OR \( SELECT COUNT_BIG\(\*\) FROM msdb\.dbo\.sysschedules AS s WHERE s\.name = N'missed-run-alarm hourly' \) > 1 "
    r"OR EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysschedules AS s WHERE s\.name = N'missed-run-alarm hourly' "
    r"AND ISNULL\(IS_SRVROLEMEMBER\(N'sysadmin', SUSER_SNAME\(s\.owner_sid\)\), 0\) <> 1 \) "
    r"OR EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysjobs AS j JOIN msdb\.dbo\.sysjobschedules AS jsc ON jsc\.job_id = j\.job_id "
    r"JOIN msdb\.dbo\.sysschedules AS s ON s\.schedule_id = jsc\.schedule_id WHERE j\.name = N'missed-run-alarm' AND s\.name <> N'missed-run-alarm hourly' \) "
    r"BEGIN THROW 50115,")
# The login that exists and is disabled, stopped inside the TRY of the proxy block, right after the login is made or found.
LOGIN_STOP = (
    r"SELECT @made_login = 1; END; IF EXISTS \( SELECT 1/0 FROM sys\.server_principals AS sp WHERE sp\.principal_id = SUSER_ID\(@proxy_account\) "
    r"AND sp\.is_disabled = 1 \) BEGIN SELECT @message = [^;]*; THROW 50116, @message, 1; END;")


# The pinned text of the 50117 stop, kept as plain text here: the count of the path is in UTF-16 code units, as msdb stores it.
LENGTH_STOP = "IF DATALENGTH(N'$(alarm_folder)\\state\\job-output.txt') / 2 > 200 BEGIN THROW 50117,"


def job_problems(install):
    """The stops that keep the script from taking over a job or a schedule of its names that it did not make, from a proxy login that is
    disabled and from a step output path that msdb would cut, and the schedule that is taken by its id, in the single-spaced text of the
    install script (the review wave of 12-09). Each stop is bound to its own condition, so a THROW that is never reached does not count."""
    problems = []
    if not re.search(JOB_STOP, install):
        problems.append("a job named missed-run-alarm that has another owner, step, start step or delete level does not stop with 50114")
    if not re.search(SCHEDULE_STOP, install):
        problems.append("a schedule of this name that the job missed-run-alarm does not hold, a second schedule of this name, or another schedule of the job, does not stop with 50115")
    if not re.search(LOGIN_STOP, install):
        problems.append("a disabled proxy login does not stop with 50116 before its rights are read")
    # The length of the path is counted in UTF-16 code units, as msdb stores it: LEN counts a character outside the BMP once under an _SC collation.
    if LENGTH_STOP not in install:
        problems.append("an alarm_folder that makes the output path longer than 200 UTF-16 code units does not stop with 50117")
    if "sp_attach_schedule @job_id = @job_id, @schedule_id = @schedule_id;" not in install:
        problems.append("the schedule is not attached to the job by its id")
    # The id of a new schedule comes from sp_add_schedule and nothing sets it again before the attach test: a later read of the newest
    # schedule of any name would attach another schedule (round 2 of PR 42, low 3).
    if not re.search(SCHEDULE_ID_FROM_ADD, install):
        problems.append("the id of a new schedule is not taken from sp_add_schedule, or something sets it again before the attach test")
    # The script never enables a login that someone disabled: an ALTER LOGIN ... ENABLE anywhere, also inside a string that is run
    # dynamically, would make the stop of 50116 never fire (round 2 of PR 42, low 3).
    if re.search(r"\bALTER\s+LOGIN\b[^;]*?\bENABLE\b", install, re.IGNORECASE):
        problems.append("the script enables a login, so the stop on a disabled proxy login never fires")
    # The decisions about the schedule id and the warnings (round 1 of PR 42, finding 3), each one bound to its own line.
    if not re.search(SCHEDULE_ID_LOOKUP, install):
        problems.append("the id of an existing schedule is not read from the schedule of this name")
    if not re.search(SCHEDULE_ADD_WHEN_NEW, install):
        problems.append("sp_add_schedule does not run only when there is no schedule of this name")
    if not re.search(SCHEDULE_ATTACH_TEST, install):
        problems.append("the schedule is not attached only when the job does not hold it yet")
    if "schedule_enabled = s.enabled" not in install:
        problems.append("the last row does not show schedule_enabled")
    if not re.search(r"FROM msdb\.dbo\.sysjobs AS j WHERE j\.job_id = @job_id AND j\.enabled = 0 \) BEGIN RAISERROR\(N'Warning: the job [^']*', 0, 1\) WITH NOWAIT; END;", install):
        problems.append("a disabled job is not warned about, or the warning does not read the job of this name")
    if not re.search(r"FROM msdb\.dbo\.sysschedules AS s WHERE s\.schedule_id = @schedule_id AND s\.enabled = 0 \) BEGIN RAISERROR\(N'Warning: the schedule [^']*', 0, 1\) WITH NOWAIT; END;", install):
        problems.append("a disabled schedule is not warned about, or the warning does not read the schedule that the script uses")
    problems.extend(stop_position_problems(install))
    return problems


# Each stop of 50114, 50115 and 50117 comes before the first statement that changes anything, as the header of the script and the README say:
# the first sp_add_job, and the first statement of the proxy block that makes a login, a credential or a proxy.
FIRST_CHANGES = ("EXECUTE msdb.dbo.sp_add_job", "CREATE LOGIN", "CREATE CREDENTIAL", "ALTER CREDENTIAL", "sp_add_proxy", "sp_update_proxy")


def stop_position_problems(install):
    problems = []
    changes = [install.index(marker) for marker in FIRST_CHANGES if marker in install]
    if "EXECUTE msdb.dbo.sp_add_job" not in install:
        return ["the install script has no sp_add_job, so the position of the stops cannot be checked"]
    first_change = min(changes)
    for code in ("50114", "50115", "50117"):
        throw = install.find(f"THROW {code},")
        if throw < 0:
            problems.append(f"THROW {code} is not in the install script")
        elif throw > first_change:
            problems.append(f"THROW {code} comes after the first statement that changes something, so the script changes things before it stops")
    # A place in the text is not a place in the run: a stop in the proxy branch, or inside an IF, is above the first change in the text and
    # still never runs for a proxy_account of none. The check batch is the text between the first two GO. Three rules together say each
    # stop runs on every path of it (#61):
    #   1. The stop follows the END of the block before it, so it is a block of its own (round 2 of PR 42, low 2).
    #   2. The BEGIN/END depth from the start of the batch to the stop is 0, so no IF or loop around it can skip it. Rule 1 alone lets
    #      a stop sit after the END of an inner IF inside a conditional, or in one conditional with the block before it.
    #   3. The check batch and the batch before it hold no RETURN, GOTO, or SET NOEXEC, PARSEONLY or FMTONLY turned on, which would skip every stop
    #      from its first statement.
    # Comments are gone from the single-spaced text, and the strings and the quoted names are emptied before the words are read.
    # They do not prove that a stop's own condition is the right one: JOB_STOP and the other pins say that.
    batches = install.split(" GO ")
    if len(batches) < 3:
        problems.append("the install script has no check batch between its first two GO, so the stops cannot be checked")
        return problems
    for code, pin in (("50114", JOB_STOP), ("50115", SCHEDULE_STOP), ("50117", re.escape(LENGTH_STOP))):
        found = re.search(r"(?:END;|END CATCH;) (" + pin + ")", batches[1])
        if not found:
            problems.append(f"THROW {code} is not a block of its own in the check batch, so it may not run on every path")
        elif block_depth(batches[1][:found.start(1)]) != 0:
            problems.append(f"THROW {code} is inside a BEGIN/END block of the check batch, so a condition around it may skip it on some path")
    # The batch before the first GO is read too: a SET NOEXEC ON at its end skips the check batch that follows.
    skips = set(re.findall(SKIP_WORDS, code_only(batches[0] + " " + batches[1], keep_names=False), re.IGNORECASE))
    for word in sorted(word.upper() for word in skips):
        problems.append(f"the check batch holds {word}, which can skip every stop")
    return problems


# The words that open and close a block of statements, as the check batch holds them. BEGIN TRY and BEGIN CATCH open one with their BEGIN, and
# END TRY and END CATCH close one with their END. A CASE expression ends in END too, so it counts as an open. BEGIN TRANSACTION, BEGIN DISTRIBUTED
# TRANSACTION, BEGIN DIALOG and BEGIN CONVERSATION are statements, not blocks, and are matched whole so that they count as nothing. So is
# END CONVERSATION @handle: the statement that ends a dialog, which is not the END of a block. It is told from the END of a CASE by the @ that
# follows it, so a CASE whose END is followed by an alias named conversation still closes.
BLOCK_WORDS = r"(?<![\w@#$.])(BEGIN\s+(?:TRAN|TRANSACTION|DISTRIBUTED|DIALOG|CONVERSATION)|END\s+CONVERSATION(?=\s+@)|BEGIN|CASE|END)(?![\w@#$])"
# The statements that leave a batch or skip the rest of it without an IF to say so (#61). NOEXEC, PARSEONLY and FMTONLY skip the run only when
# they are turned on, so a SET of one of them OFF is not a skip.
SKIP_WORDS = r"(?<![\w@#$.])(RETURN|GOTO|(?:NOEXEC|PARSEONLY|FMTONLY)(?!\s+OFF(?![\w@#$])))(?![\w@#$])"


def block_depth(text):
    """The BEGIN/END depth at the end of text, with its comments, strings and quoted names taken out first: 0 at the start of a batch, one
    more inside each BEGIN, CASE or BEGIN TRY, one less after each END (#61)."""
    depth = 0
    for word in re.findall(BLOCK_WORDS, code_only(text, keep_names=False), re.IGNORECASE):
        word = word.upper()
        depth += -1 if word == "END" else 1 if word in ("BEGIN", "CASE") else 0
    return depth


def move_stop_to_the_end(install, code):
    """The text of the install script with the whole IF block of THROW <code> moved after its last statement. The block starts at the first IF
    after the statement before it (a block of these stops holds no semicolon until its END;), so a block with a nested EXISTS moves whole."""
    throw = install.index(f"THROW {code},")
    end = install.index("END;", throw) + len("END;")
    start = install.rfind("; IF ", 0, throw) + 2
    return install[:start] + install[end:].lstrip() + " " + install[start:end]


def stop_block(install, code):
    """The install text without the IF block of THROW <code>, and the block (cut the same way as in move_stop_to_the_end)."""
    throw = install.index(f"THROW {code},")
    end = install.index("END;", throw) + len("END;")
    start = install.rfind("; IF ", 0, throw) + 2
    return install[:start] + install[end:].lstrip(), install[start:end]


def move_stop_after(install, code, anchor):
    """The text of the install script with the block of THROW <code> moved to just after the one place of the text that is <anchor>."""
    rest, block = stop_block(install, code)
    assert rest.count(anchor) == 1, anchor
    return rest.replace(anchor, anchor + " " + block)


def wrap_stop_in(install, code, condition):
    """The text of the install script with the block of THROW <code> inside IF <condition> BEGIN ... END;"""
    _, block = stop_block(install, code)
    at = install.index(block)
    return install[:at] + f"IF {condition} BEGIN {block} END; " + install[at + len(block):].lstrip()


def wrap_through(install, first_code, last_code, opening, closing="END;"):
    """The text of the install script with everything from the block of THROW <first_code> to the end of the block of THROW <last_code>
    between <opening> and <closing> (one conditional or TRY around the blocks before a stop and the stop itself)."""
    first, last = stop_block(install, first_code)[1], stop_block(install, last_code)[1]
    start, end = install.index(first), install.index(last) + len(last)
    assert start < end
    return install[:start] + f"{opening} {install[start:end]} {closing} " + install[end:].lstrip()


def wrap_behind_inner_if(install, code, condition):
    """The text of the install script with the block of THROW <code> after the END of an inner IF, both inside IF <condition> BEGIN ... END;
    so the stop follows an END; and still sits inside the conditional."""
    _, block = stop_block(install, code)
    at = install.index(block)
    return install[:at] + f"IF {condition} BEGIN IF 1 = 1 BEGIN PRINT 1; END; {block} END; " + install[at + len(block):].lstrip()


def start_check_batch_with(install, statement, end_of_batch=""):
    """The text of the install script with <statement> as the first statement of the check batch, and <end_of_batch> at its end."""
    first_go = install.index(" GO ") + len(" GO ")
    second_go = install.index(" GO ", first_go)
    return install[:first_go] + statement + " " + install[first_go:second_go] + " " + end_of_batch + install[second_go:]


SCHEDULE_ID_LOOKUP = r"DECLARE @schedule_id integer = \( SELECT s\.schedule_id FROM msdb\.dbo\.sysschedules AS s WHERE s\.name = @schedule_name \); "
SCHEDULE_ADD_WHEN_NEW = r"IF @schedule_id IS NULL BEGIN EXECUTE msdb\.dbo\.sp_add_schedule "
SCHEDULE_ATTACH_TEST = (
    r"IF NOT EXISTS \( SELECT 1/0 FROM msdb\.dbo\.sysjobschedules AS js "
    r"WHERE js\.job_id = @job_id AND js\.schedule_id = @schedule_id \) BEGIN EXECUTE msdb\.dbo\.sp_attach_schedule ")
# The id from sp_add_schedule and the attach test as one run of text: nothing sets the id between them.
SCHEDULE_ID_FROM_ADD = r"@schedule_id = @schedule_id OUTPUT; END; " + SCHEDULE_ATTACH_TEST


# The two batches of the install script that install_stops_test.sql runs as a copy, each with the text that the copy changes: the batch that holds the
# job and the schedule (with the names of the test) and the batch that makes the login of the proxy account (with the name of a SQL login).
STOPS_COPIES = (
    ("job batch", "@job_batch", "DECLARE\n    @job_name",
     (("@job_name sysname = N'missed-run-alarm'", "@job_name sysname = N'awl_jtest_alarm'"),
      ("@schedule_name sysname = N'missed-run-alarm hourly'", "@schedule_name sysname = N'awl_jtest_alarm hourly'"))),
    ("proxy login batch", "@login_batch", "DECLARE\n    @proxy_account", (("N'$(proxy_account)'", "N'awl_jtest_sqlproxy'"),)),
)


def stops_copy_problems(install, live):
    """What differs between the batches of the install script and the copies that install_stops_test.sql runs. Both files are read as written,
    comments and all, and the copy has its quotes doubled, as it sits in a string."""
    problems = []
    batches = re.split(r"(?m)^GO[ \t]*$", install)
    for name, variable, start, changes in STOPS_COPIES:
        found = [batch for batch in batches if start in batch]
        if len(found) != 1:
            problems.append(f"the {name} is not one batch of the install script")
            continue
        # The whole batch is compared, from its first character, so a statement above its DECLARE is checked too. Only the comment in front of the
        # code is left out: the copy is the text after it (see the header of install_stops_test.sql).
        text = found[0].strip("\n")
        if text.startswith("/*"):
            text = text[text.index("*/") + len("*/"):].strip("\n")
        for old, new in changes:
            if old not in text:
                problems.append(f"the {name} of the install script has no {old}")
            text = text.replace(old, new)
        copy = re.search(re.escape(variable) + r" nvarchar\(max\) =\nN'((?:[^']|'')*)'[,;]", live)
        if not copy:
            problems.append(f"the {name} is not in the live test")
        elif copy.group(1) != text.replace("'", "''"):
            problems.append(f"the {name} of the live test is not the one of the install script")
    return problems


class InstallScriptTests(unittest.TestCase):
    """No case runs the install script, so these pin the wiring of the proxy rights check (#54). The decisions themselves
    are run by proxy_check_test.sql on a test instance, and the sql job of CI runs it."""

    def test_every_answer_of_the_rights_check_comes_back_and_is_used(self):
        self.assertEqual(install_problems(single_spaced(INSTALL), single_spaced(LIVE_TEST)), [])

    def test_the_copies_in_the_live_stops_test_are_the_batches_of_the_install_script(self):
        # install_stops_test.sql runs the job batch and the proxy login batch from a copy: a change to one side only must fail here.
        install, live = raw_text(INSTALL), raw_text(STOPS_TEST)
        self.assertEqual(stops_copy_problems(install, live), [])
        for what, planted_install, planted_live in (
                ("the stop of a job that the script did not make", install, live.replace("THROW 50118,", "THROW 50999,", 1)),
                ("the stop of a schedule that the job does not hold", install.replace("THROW 50119,", "THROW 50999,", 1), live),
                ("the stop of a login that is not a Windows user", install.replace("sp.type <> N'U'", "sp.type <> N'S'", 1), live),
                ("a statement above the DECLARE of the job batch", install.replace("DECLARE\n    @job_name sysname", "SELECT 1;\nDECLARE\n    @job_name sysname", 1), live),
                ("a statement above the DECLARE of the proxy login batch",
                 install.replace("DECLARE\n    @proxy_account sysname", "SELECT 1;\nDECLARE\n    @proxy_account sysname", 1), live)):
            with self.subTest(defect=what):
                self.assertNotEqual((planted_install, planted_live), (install, live))
                self.assertTrue(stops_copy_problems(planted_install, planted_live), f"the planted defect '{what}' passed")

    def test_a_comment_does_not_hold_the_password_variable(self):
        # sqlcmd puts the value in a comment too, so the raw text, comments and all, holds the variable in the two credential statements only.
        raw = raw_text(INSTALL)
        self.assertEqual(raw.count("$(proxy_password)"), 2)
        self.assertNotEqual(raw.replace("GO\n", "GO\n-- $(proxy_password)\n", 1).count("$(proxy_password)"), 2)

    def test_the_set_lines_leave_both_options_on_for_the_check_batch(self):
        self.assertEqual(set_problems(raw_text(INSTALL), raw_text(LIVE_TEST)), [])

    def test_a_comment_that_names_the_throw_of_50112_is_not_a_second_throw(self):
        # T4 of field-2's review of PR 77 (#79): a line comment and a block comment that hold the text, which are not code. The raw text
        # goes in, because the single-spaced text has no comments left (field-1's review of PR 81).
        install = raw_text(INSTALL)
        self.assertEqual(throw_problems(install), [])
        for comment in ("-- THROW 50112, x\n", "/* THROW 50112, x */\n", "/* /* */ THROW 50112, x */\n"):
            with self.subTest(comment=comment):
                self.assertEqual(throw_problems(comment + install), [])
        self.assertEqual(len(throw_problems(install + "\nTHROW 50112, N'x', 1;\n")), 1)
        # A THROW 50112 in a string is not a statement of the script either (field-1's finding 3 on PR 81, #94).
        self.assertEqual(throw_problems(install + "\nSELECT N'THROW 50112, x';\n"), [])

    def test_a_quoted_name_is_not_a_string_or_a_comment(self):
        # field-1's finding 5 on PR 81: a quote or two dashes in a name in brackets or double quotes.
        for text in ("SELECT [a--b] Z", "SELECT [a'b] Z", "SELECT [a]]--b] Z", 'SELECT "a--b" Z', 'SELECT "a\'b" Z'):
            with self.subTest(text=text):
                self.assertEqual(code_only(text), text)
        self.assertEqual(code_only("SELECT [a'b] -- c\nSELECT 'x[y'"), "SELECT [a'b] \nSELECT ''")
        # With keep_names unset (#94) the contents go and the delimiters stay. A name that never closes keeps the rest as code, as before,
        # so an OFF after it is still read.
        self.assertEqual(code_only("SELECT [a]]--b], \"c'd\", \"e\"\"f\"", keep_names=False), 'SELECT [], "", ""')
        self.assertEqual(code_only("SELECT [a\nSET X OFF;", keep_names=False), "SELECT [a\nSET X OFF;")

    def test_a_script_without_the_call_that_runs_the_check_batch_is_a_problem(self):
        install, live = raw_text(INSTALL), raw_text(LIVE_TEST)
        self.assertEqual(set_problems(install.replace("master.sys.sp_executesql", "master.sys.sp_who"), live),
                         ["the call that runs the check batch is not in the install script"])
        self.assertEqual(set_problems(install, re.sub(r"sp_executesql(\s+@check_sql)", r"sp_who\1", live)),
                         ["the call that runs the check batch is not in the live test"])

    def test_a_set_of_other_options_is_neither_of_the_two(self):
        install, live = raw_text(INSTALL), raw_text(LIVE_TEST)
        for option in ("QUOTED_IDENTIFIER", "ANSI_NULLS"):
            self.assertIsNone(last_set("SET NOCOUNT, XACT_ABORT ON;", option))
            self.assertEqual(last_set("SET NOCOUNT, XACT_ABORT OFF;\nSET ANSI_NULLS, QUOTED_IDENTIFIER ON;", option), "ON")
        # An OFF of two other options after the ON line is not a problem.
        planted = install.replace("SET ANSI_NULLS ON;", "SET ANSI_NULLS ON;\nSET NOCOUNT, XACT_ABORT OFF;", 1)
        self.assertNotEqual(planted, install)
        self.assertEqual(set_problems(planted, live), [])

    def test_a_set_that_is_not_a_session_set_is_not_read(self):
        # n04 of field-1's review of PR 81 (#94): after the ON line, an ALTER DATABASE option OFF is not a session SET, whatever the name.
        install, live = raw_text(INSTALL), raw_text(LIVE_TEST)
        for name in ("CURRENT", "[a'b]", '"a--b"', "sales"):
            for option, where in (("QUOTED_IDENTIFIER", "install"), ("ANSI_NULLS", "live")):
                with self.subTest(name=name, option=option):
                    text = install if where == "install" else live
                    planted = off_in_a_form(option, f"ALTER DATABASE {name} SET {{option}} OFF;")(text)
                    self.assertNotEqual(planted, text)
                    self.assertEqual(set_problems(planted, live) if where == "install" else set_problems(install, planted), [])
        # A name that ends in SET is not the word (field-1's m21), and a SET in a name is not read (n01, n02).
        self.assertEqual(last_set("SET ANSI_NULLS ON; SELECT 1 AS RESET ANSI_NULLS OFF;", "ANSI_NULLS"), "ON")
        self.assertEqual(last_set(code_only("SET ANSI_NULLS OFF; SELECT 1 AS [SET ANSI_NULLS ON];", keep_names=False), "ANSI_NULLS"), "OFF")
        self.assertEqual(last_set("ALTER DATABASE CURRENT SET ANSI_NULLS ON;\nSET ANSI_NULLS OFF;", "ANSI_NULLS"), "OFF")
        # field-1's finding 1 on PR 109 (#115): every character the lookbehind and the skip's name list is pinned, and the skip reads any
        # white space (a line break, a tab, more than one space) between its words.
        for option in ("QUOTED_IDENTIFIER", "ANSI_NULLS"):
            with self.subTest(option=option):
                # A SET that follows $, # or @ is part of a name, so an ON before it stays the last SET.
                for mark in ("$", "#", "@"):
                    self.assertEqual(last_set(f"SET {option} ON;\nSELECT 1 AS x{mark}SET {option} OFF;", option), "ON", mark)
                # A name of $, # or @ characters, in lowercase, still makes the SET after it a database option.
                for name in ("a$b", "a#b", "@a", "#a"):
                    self.assertEqual(last_set(f"SET {option} OFF;\nalter database {name} set {option} on;", option), "OFF", name)
                # A line break, a tab or two spaces between ALTER and DATABASE, or between DATABASE and its name, are still the skip.
                for gap in ("\n\t", "  ", "\t", "\r\n"):
                    self.assertEqual(last_set(f"SET {option} OFF;\nALTER{gap}DATABASE CURRENT SET {option} ON;", option), "OFF", repr(gap))
                    self.assertEqual(last_set(f"SET {option} OFF;\nALTER DATABASE{gap}CURRENT SET {option} ON;", option), "OFF", repr(gap))

    def test_ansi_defaults_is_a_set_of_both_options(self):
        # field-2's finding 2 on PR 81 (#98): ANSI_DEFAULTS sets ANSI_NULLS and QUOTED_IDENTIFIER, ON or OFF.
        for option in ("QUOTED_IDENTIFIER", "ANSI_NULLS"):
            with self.subTest(option=option):
                self.assertEqual(last_set(f"SET {option} ON;\nSET ANSI_DEFAULTS OFF;", option), "OFF")
                self.assertEqual(last_set(f"SET {option} OFF;\nSET ANSI_DEFAULTS ON;", option), "ON")
                self.assertEqual(last_set("SET ansi_defaults on;", option), "ON")
                # The PR 94 rules hold for it: a database option is not a session SET, and a name holds no SET.
                self.assertEqual(last_set(f"SET {option} ON;\nALTER DATABASE CURRENT SET ANSI_DEFAULTS OFF;", option), "ON")
                self.assertEqual(last_set(code_only(f"SET {option} ON; SELECT 1 AS [SET ANSI_DEFAULTS OFF];", keep_names=False), option), "ON")
                self.assertEqual(last_set(code_only(f"SET {option} OFF; SELECT 1 AS \"SET ANSI_DEFAULTS ON\";", keep_names=False), option), "OFF")
        # Another option in the group is neither of the two.
        self.assertIsNone(last_set("SET ANSI_WARNINGS ON;", "ANSI_NULLS"))
        # ANSI_DEFAULTS does not set ARITHABORT (field-1's finding 1 on PR 95, #107).
        self.assertEqual(last_set("SET ARITHABORT ON;\nSET ANSI_DEFAULTS OFF;", "ARITHABORT"), "ON")
        self.assertIsNone(last_set("SET ANSI_DEFAULTS OFF;", "ARITHABORT"))

    def test_the_single_spaced_text_has_no_comments(self):
        # field-2's finding 1 on PR 81 (#98): a comment must not stand in for a line of code, so the single-spaced text drops them.
        self.assertEqual(single_spaced_text("SELECT N'a -- b';\n-- SELECT 1;\n/* /* */ SELECT 2; */ SELECT 3;"), "SELECT N'a -- b'; SELECT 3;")
        # A block comment is a space between two words, as SQL Server reads it (field-2's finding 1 on PR 95, #107).
        self.assertEqual(single_spaced_text("SELECT 1/**/AS a;"), "SELECT 1 AS a;")
        self.assertEqual(last_set(code_only("SET ANSI_NULLS/**/OFF;", keep_names=False), "ANSI_NULLS"), "OFF")

    def test_each_planted_defect_in_the_set_lines_is_found(self):
        install, live = raw_text(INSTALL), raw_text(LIVE_TEST)
        for what, where, change in SET_PLANTS:
            with self.subTest(defect=what):
                found = set_problems(change(install), live) if where == "install" else set_problems(install, change(live))
                self.assertTrue(found, f"the planted defect '{what}' passed")

    def test_each_planted_defect_in_the_wiring_is_found(self):
        install, live = single_spaced(INSTALL), single_spaced(LIVE_TEST)
        for what, where, old, new in INSTALL_PLANTS:
            with self.subTest(defect=what):
                text = install if where == "install" else live
                self.assertEqual(text.count(old), 1, old)
                planted = text.replace(old, new)
                found = install_problems(planted, live) if where == "install" else install_problems(install, planted)
                self.assertTrue(found, f"the planted defect '{what}' passed")

    def test_the_stops_come_before_the_first_change_and_a_stop_moved_to_the_end_is_found(self):
        # Round 1 of PR 42, finding 3: the header and the README say the stops of 50114, 50115 and 50117 come before anything is changed.
        install = single_spaced(INSTALL)
        self.assertEqual(stop_position_problems(install), [])
        for code in ("50114", "50115", "50117"):
            with self.subTest(stop=code):
                moved = move_stop_to_the_end(install, code)
                self.assertEqual(sorted(moved.split()), sorted(install.split()), "the move changed the words of the script")
                self.assertTrue(stop_position_problems(moved), f"THROW {code} at the end of the script passed")
                self.assertTrue(job_problems(moved), f"THROW {code} at the end of the script passed job_problems")

    def test_a_stop_that_does_not_run_on_every_path_is_found(self):
        # Round 2 of PR 42, low 2: a stop moved into the proxy branch, or into the block of 50109, or wrapped in an IF, is above the first change
        # in the text and still never runs for a proxy_account of none, so the install goes on as it did before the stops.
        install = single_spaced(INSTALL)
        proxy_branch = "IF @proxy_account NOT IN (N'none', N'remove') BEGIN"
        block_of_50109 = "AND js.proxy_id IS NOT NULL ) BEGIN"
        for code in ("50114", "50115", "50117"):
            plants = (
                ("moved into the proxy branch", move_stop_after(install, code, proxy_branch)),
                ("moved into the block of 50109", move_stop_after(install, code, block_of_50109)),
                ("wrapped in an IF on proxy_account", wrap_stop_in(install, code, "N'$(proxy_account)' <> N'none'")),
                ("wrapped in IF 1 = 0", wrap_stop_in(install, code, "1 = 0")),
            )
            for what, planted in plants:
                with self.subTest(stop=code, plant=what):
                    if what.startswith("moved"):
                        self.assertEqual(sorted(planted.split()), sorted(install.split()), "the move changed the words of the script")
                    self.assertTrue(stop_position_problems(planted), f"THROW {code} {what} passed")
                    self.assertTrue(job_problems(planted), f"THROW {code} {what} passed job_problems")
                    self.assertTrue(install_problems(planted, single_spaced(LIVE_TEST)), f"THROW {code} {what} passed install_problems")
            # A stop right after the CATCH of xp_fileexist is still at the top of the check batch, so it passes: the rule is not a
            # ban on any move.
            with self.subTest(stop=code, plant="moved to just after the CATCH of xp_fileexist"):
                moved = move_stop_after(install, code, "@python_exists = 1, @folder_exists = 1; END CATCH;")
                self.assertEqual(stop_position_problems(moved), [])

    def test_a_stop_that_a_conditional_or_a_jump_can_skip_is_found(self):
        # #61: each plant follows an END; or END CATCH; directly, so it passes the rule that a stop is a block of its own, and still skips a
        # stop on some path (a, b) or on every path (c). The install script itself is the control: it passes with no problem.
        install = single_spaced(INSTALL)
        self.assertEqual(stop_position_problems(install), [])
        plants = []
        for code in ("50114", "50115", "50117"):
            plants.append((f"THROW {code} after the END of an inner IF inside a conditional", wrap_behind_inner_if(install, code, "1 = 0")))
        for code in ("50114", "50115"):
            plants.append((f"one IF around the block of 50111 through the stop of {code}", wrap_through(install, "50111", code, "IF 1 = 0 BEGIN")))
        plants.extend((
            ("the blocks of 50109 and 50114 in one IF on proxy_account",
             wrap_through(install, "50109", "50114", "IF N'$(proxy_account)' <> N'none' BEGIN")),
            ("the blocks of 50105 and 50117 in a TRY with an empty CATCH",
             wrap_through(install, "50105", "50117", "BEGIN TRY", "END TRY BEGIN CATCH END CATCH;")),
            ("RETURN as the first statement of the check batch", start_check_batch_with(install, "RETURN;")),
            ("GOTO as the first statement of the check batch", start_check_batch_with(install, "GOTO finished;", "finished:")),
            ("SET NOEXEC ON as the first statement of the check batch", start_check_batch_with(install, "SET NOEXEC ON;")),
            # PR 67, review of field-2 (Low 1): the other two options that skip the run, and a skip in the batch before the first GO.
            ("SET PARSEONLY ON as the first statement of the check batch", start_check_batch_with(install, "SET PARSEONLY ON;")),
            ("SET FMTONLY ON as the first statement of the check batch", start_check_batch_with(install, "SET FMTONLY ON;")),
            ("SET NOEXEC ON at the end of the batch before the first GO", install.replace(" GO ", " SET NOEXEC ON; GO ", 1)),
        ))
        for what, planted in plants:
            with self.subTest(plant=what):
                self.assertNotEqual(planted, install)
                self.assertTrue(stop_position_problems(planted), f"{what} passed")
                self.assertTrue(job_problems(planted), f"{what} passed job_problems")

    def test_words_of_the_rule_in_a_message_or_a_variable_are_not_a_problem(self):
        # #65: BEGIN, END, CASE, RETURN, GOTO and NOEXEC in a message, and variables named @end and @return, are not blocks or jumps.
        install = single_spaced(INSTALL)
        text = start_check_batch_with(install, "DECLARE @end integer = 1, @return integer = 2; PRINT N'BEGIN END CASE RETURN GOTO NOEXEC'; SELECT [return], \"goto\";")
        self.assertNotEqual(text, install)
        self.assertEqual(stop_position_problems(text), [])
        # A BEGIN TRANSACTION before a stop is a statement, not a block: the depth stays 0.
        self.assertEqual(stop_position_problems(start_check_batch_with(install, "BEGIN TRANSACTION; COMMIT;")), [])
        # PR 67, review of field-2 (Low 1): turning NOEXEC, PARSEONLY or FMTONLY OFF skips nothing, in the check batch or the one before it.
        for option in ("NOEXEC", "PARSEONLY", "FMTONLY"):
            with self.subTest(option=option):
                self.assertEqual(stop_position_problems(start_check_batch_with(install, f"SET {option} OFF;")), [])
                self.assertEqual(stop_position_problems(install.replace(" GO ", f" SET {option} OFF; GO ", 1)), [])
        # PR 67, review of field-2 (Low 2): END CONVERSATION @handle is a statement, so it is not the END of a block.
        for statement in ("END CONVERSATION @h;", "END CONVERSATION @h WITH CLEANUP;"):
            with self.subTest(statement=statement):
                text = start_check_batch_with(install, f"DECLARE @h uniqueidentifier; {statement}")
                self.assertNotEqual(text, install)
                self.assertEqual(stop_position_problems(text), [])

    def test_the_depth_of_a_block_counts_try_catch_and_case_and_reads_no_string(self):
        # #61: BEGIN TRY / END TRY and BEGIN CATCH / END CATCH are one block each, CASE ends in END, and a word in a string, a comment or a
        # name is no block.
        self.assertEqual(block_depth("BEGIN TRY SELECT 1; END TRY BEGIN CATCH SELECT 2; END CATCH;"), 0)
        self.assertEqual(block_depth("BEGIN TRY SELECT 1; END TRY BEGIN CATCH SELECT 2;"), 1)
        self.assertEqual(block_depth("IF 1 = 1 BEGIN IF 2 = 2 BEGIN SELECT 1; END;"), 1)
        self.assertEqual(block_depth("SELECT CASE WHEN 1 = 1 THEN 2 END AS x; IF 1 = 1 BEGIN SELECT 1;"), 1)
        self.assertEqual(block_depth("BEGIN TRAN; BEGIN TRANSACTION t; BEGIN DISTRIBUTED TRANSACTION; BEGIN DIALOG d; BEGIN CONVERSATION TIMER (@h); IF 1 = 1 BEGIN"), 1)
        self.assertEqual(block_depth("SELECT N'BEGIN', [BEGIN], \"BEGIN\" /* BEGIN */ -- BEGIN\n, @begin, s.end;"), 0)
        # PR 67, review of field-2 (Low 2): END CONVERSATION @h counts as neither an open nor a close. The old pattern read it as a close, so the
        # first line is -1 and not 0, and the second is 0 and not 1: an open block that it hid from the rule.
        self.assertEqual(block_depth("DECLARE @h uniqueidentifier; END CONVERSATION @h;"), 0)
        self.assertEqual(block_depth("IF 1 = 0 BEGIN DECLARE @h uniqueidentifier; END CONVERSATION @h; IF 1 = 1 BEGIN PRINT 1; END;"), 1)
        # A CASE whose END is followed by an alias named conversation, with no @, is still closed.
        self.assertEqual(block_depth("SELECT CASE WHEN 1 = 1 THEN 2 END conversation; IF 1 = 1 BEGIN SELECT 1;"), 1)


WRAPPER = os.path.join(os.path.dirname(HERE), "install_missed_run_alarm.ps1")
# The stub that stands in for sqlcmd: it records its arguments and whether proxy_password, and the right value, is in its environment, and exits
# with the code in STUB_EXIT. The password of the tests is a test value.
STUB_PY = """import json, os, sys
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": sys.argv[1:], "has_password": "proxy_password" in os.environ,
                             "password_is_right": os.environ.get("proxy_password") == os.environ.get("STUB_EXPECT")}) + "\\n")
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""
TEST_PASSWORD = "Test-pw 123"
POWERSHELL_COMMAND = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]


def run_wrapper(wrapper, account, given=None, stub_exit=0, input_text="", alarm_folder="C:\\ProgramData\\AlarmHost"):
    """Run the wrapper in Windows PowerShell with a stub sqlcmd first on the PATH. Returns the exit code, the stderr text, the calls that the
    stub recorded and the stdout text. password is the value of proxy_password in the environment, or None for a variable that is not set. The child runs
    with -NonInteractive, so an unset password is a refusal here. The path where a person types the answer is not run: a try with a piped answer
    and no -NonInteractive did not return."""
    with tempfile.TemporaryDirectory() as folder:
        stub_dir = os.path.join(folder, "stub")
        os.mkdir(stub_dir)
        with open(os.path.join(stub_dir, "stub.py"), "w", encoding="utf-8", newline="") as handle:
            handle.write(STUB_PY)
        with open(os.path.join(stub_dir, "sqlcmd.cmd"), "w", encoding="utf-8", newline="") as handle:
            handle.write(f'@echo off\r\n"{sys.executable}" "{os.path.join(stub_dir, "stub.py")}" %*\r\nexit /b %errorlevel%\r\n')
        log = os.path.join(folder, "calls.jsonl")
        env = dict(os.environ)
        # A child powershell.exe 5.1 breaks on the PSModulePath of a PowerShell 7 parent, so it gets its own default.
        env.pop("PSModulePath", None)
        env.pop("proxy_password", None)
        env.update({"PATH": stub_dir + os.pathsep + env.get("PATH", ""), "STUB_LOG": log, "STUB_EXIT": str(stub_exit), "STUB_EXPECT": TEST_PASSWORD})
        if given is not None:
            env["proxy_password"] = given
        done = subprocess.run(
            POWERSHELL_COMMAND + [wrapper, "-Server", "testserver", "-PythonPath", "C:\\Program Files\\Python312\\python.exe",
                                  "-AlarmFolder", alarm_folder, "-ProxyAccount", account],
            input=input_text, capture_output=True, text=True, env=env, timeout=120)
        calls = []
        if os.path.exists(log):
            with open(log, encoding="utf-8") as handle:
                calls = [json.loads(line) for line in handle if line.strip()]
        return done.returncode, done.stderr, calls, done.stdout


def wrapper_problems(wrapper):
    """What is wrong with the wrapper, as a list of problems. Each line of the contract is one run against the stub."""
    problems = []
    account = "TESTDOMAIN\\alarm_proxy"
    # No password in the environment and nothing to read: it refuses, with exit code 1, and never calls sqlcmd.
    for password in (None, ""):
        code, stderr, calls, stdout = run_wrapper(wrapper, account, given=password)
        if code != 1 or calls or "empty" not in stderr:
            problems.append(f"password {'unset' if password is None else 'empty'}: exit {code}, {len(calls)} calls, stderr {stderr.strip()[:80]!r}, wanted exit 1, no call and a message")
    # A password with a single quote cannot go in the credential batch, so it is refused the same way.
    code, stderr, calls, stdout = run_wrapper(wrapper, account, given="it's")
    if code != 1 or calls:
        problems.append(f"password with a single quote: exit {code}, {len(calls)} calls, wanted exit 1 and no call")
    # A password in the environment: one call, with the password in the environment of sqlcmd and nowhere in its arguments.
    code, stderr, calls, stdout = run_wrapper(wrapper, account, given=TEST_PASSWORD, stub_exit=0)
    if code != 0 or len(calls) != 1:
        problems.append(f"password set: exit {code}, {len(calls)} calls, wanted exit 0 and one call")
    elif not (calls[0]["has_password"] and calls[0]["password_is_right"]):
        problems.append("password set: the stub did not get the password in its environment")
    elif any(TEST_PASSWORD in arg or "proxy_password" in arg for arg in calls[0]["args"]) or TEST_PASSWORD in stderr or TEST_PASSWORD in stdout:
        problems.append("password set: the password or its name is on the command line or in the output")
    else:
        args = calls[0]["args"]
        for wanted in ("-b", "-E"):
            if wanted not in args:
                problems.append(f"password set: sqlcmd got no {wanted}")
        for wanted in ("python_path=C:\\Program Files\\Python312\\python.exe", "alarm_folder=C:\\ProgramData\\AlarmHost", f"proxy_account={account}", "testserver"):
            if wanted not in args:
                problems.append(f"password set: sqlcmd got no {wanted}")
    # A folder with a trailing backslash reaches sqlcmd without it. With a space in the folder, Windows PowerShell 5.1 sent the quote that
    # closes the argument as part of the value, so the next argument (proxy_account) arrived glued to it and went missing (PR 31, round 2).
    for folder in ("C:\\ProgramData\\Alarm Host\\", "C:\\ProgramData\\AlarmHost\\", "C:\\ProgramData\\Alarm Host\\\\"):
        code, stderr, calls, stdout = run_wrapper(wrapper, account, given=TEST_PASSWORD, alarm_folder=folder)
        if code != 0 or len(calls) != 1:
            problems.append(f"folder {folder!r}: exit {code}, {len(calls)} calls, wanted exit 0 and one call")
            continue
        args = calls[0]["args"]
        for wanted in (f"alarm_folder={folder.rstrip(chr(92))}", f"proxy_account={account}"):
            if wanted not in args:
                problems.append(f"folder {folder!r}: sqlcmd got no argument {wanted!r}, it got {args[-3:]!r}")
    # The exit code of sqlcmd comes back.
    code, stderr, calls, stdout = run_wrapper(wrapper, account, given=TEST_PASSWORD, stub_exit=3)
    if code != 3:
        problems.append(f"sqlcmd exit 3: the wrapper exited {code}")
    # none and remove need no password: no refusal, and the stub gets the variable defined as a placeholder text, never a real password.
    for word in ("none", "remove"):
        code, stderr, calls, stdout = run_wrapper(wrapper, word, given=None, stub_exit=5)
        if code != 5 or len(calls) != 1 or not calls[0]["has_password"] or calls[0]["password_is_right"]:
            problems.append(f"{word}: exit {code}, {len(calls)} calls, wanted exit 5 (the stub's) and one call with the variable defined as a placeholder")
    return problems


# Each plant is (what, old text, new text) in the wrapper. The text is in the wrapper once.
WRAPPER_PLANTS = [
    ("an empty password does not stop", "Stop-Install 'The password of the proxy account is empty", "Write-Host 'The password of the proxy account is empty"),
    ("a single quote does not stop", "Stop-Install 'The password of the proxy account holds", "Write-Host 'The password of the proxy account holds"),
    ("the password goes to sqlcmd on the command line", '"proxy_account=$ProxyAccount"', '"proxy_account=$ProxyAccount" "proxy_pass' + 'word=$password"'),
    ("the password is written to the output before sqlcmd runs", "& sqlcmd -S $Server", "Write-Host $password; & sqlcmd -S $Server"),
    ("-b is not passed", "-E -b -i", "-E -i"),
    ("a trailing backslash of the folder is kept", "$AlarmFolder = $AlarmFolder.TrimEnd('\\')", "$AlarmFolder = $AlarmFolder"),
    ("the exit code of sqlcmd is lost", "exit $exitCode", "exit 0"),
    ("none asks for a password", "($ProxyAccount -ne 'none') -and ($ProxyAccount -ne 'remove')", "$true"),
]


@unittest.skipUnless(os.name == "nt", "the wrapper is a PowerShell script that the tests run in Windows PowerShell, with a stub sqlcmd.cmd")
class InstallWrapperTests(unittest.TestCase):
    """install_missed_run_alarm.ps1 is the check that the install script cannot make, because a test of the password in T-SQL puts the password
    in the text of its own statement. The tests run it with a stub sqlcmd (PR 31, round 1, F1)."""

    def test_the_wrapper_keeps_its_contract(self):
        self.assertEqual(wrapper_problems(WRAPPER), [])

    def test_each_planted_defect_in_the_wrapper_is_found(self):
        original = raw_text(WRAPPER)
        with tempfile.TemporaryDirectory() as folder:
            for number, (what, old, new) in enumerate(WRAPPER_PLANTS):
                with self.subTest(defect=what):
                    self.assertEqual(original.count(old), 1, old)
                    planted = os.path.join(folder, f"wrapper_{number}.ps1")
                    with open(planted, "w", encoding="utf-8", newline="") as handle:
                        handle.write(original.replace(old, new))
                    self.assertTrue(wrapper_problems(planted), f"the planted defect '{what}' passed")


if __name__ == "__main__":
    unittest.main()
