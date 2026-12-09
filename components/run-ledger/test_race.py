"""Race test for run-ledger: callers that race on one effect key must not both get go.

One SQL session cannot race itself, so this test opens several sessions at once.
Python 3.10 or later, standard library only. It runs each query with sqlcmd, which
must be on the PATH, and it needs the server name:

    python components/run-ledger/test_race.py --server <server>

or set the environment variable RUN_LEDGER_SERVER instead of --server. The login is
Windows authentication (sqlcmd -E). The database is AgentWorkflowsLab, or the one
that --database names, and the test refuses to run in any other database name.

To use a driver or another login, give --runner (or RUN_LEDGER_RUNNER) instead: a
command line where {query} stands for the query text. The command must print the
result rows of the query, and it must print an error message for a query that
fails. For example, with SQL authentication:

    python components/run-ledger/test_race.py --runner "sqlcmd -S <server> -d AgentWorkflowsLab -U <login> -b -h -1 -W -s | -Q {query}"

sqlcmd reads the password from the environment variable SQLCMDPASSWORD, so set
that variable and leave -P out of the runner string: a password on the command
line shows in the process list.

Install run-ledger first. The test uses the workflow name test-race, and it
deletes only the rows of that workflow, before the first round and after the last.
The login needs VIEW SERVER STATE, because the gate below reads sys.dm_exec_requests.

Each round starts a run, and then N callers each wait for the same moment on the
server clock and call run_ledger_begin_step on the same effect key. Even rounds
race for a new effect key. Odd rounds race for a claim that ended as failed,
which a different statement of the procedure hands out. Every round must give
exactly one go, every other caller must get in_progress, and the table must hold
one row for the key, started, with the expected attempts count.

The callers run EXECUTE directly, so each statement commits on its own, as it
does for a real caller. A caller that connects after the start time does not wait,
and the round is reported as not raced, so a slow connection fails the test and
cannot hang it.

A start time alone does not make calls overlap: sessions wake from WAITFOR some
milliseconds apart, and a procedure that reads a claim and then writes it has a
gap of microseconds. So each round also runs a gate session. It opens a
transaction and takes a shared table lock (TABLOCK, HOLDLOCK) on dbo.run_ledger_step
before the start time, then polls sys.dm_exec_requests until the number of requests blocked by its
own session is the number of callers, with a time limit. A request counts when its
blocking_session_id is the gate's session, or a session that is itself counted:
the lock manager splits a table lock into partitions, and a caller that waits on
one partition can name another waiting caller as its blocker. Every caller is then
waiting on the gate at its first write of the step table, or at a locking read, and
the gate commits, so all of them are released together. The lock is shared and not
exclusive on purpose: a plain read of the step table passes the gate, so a procedure
that reads a claim and then writes it has every caller past the read before any
caller writes. With TABLOCKX the callers were released one after another and the
first finished its read and write before the rest had read, so 1 round of 6 passed
against a read-then-write procedure. A
round where fewer callers than that were blocked fails, and says how many were.
The exit code is 0 only when every round raced, was gated and passed.
"""

import argparse
import os
import re
import shlex
import subprocess
import sys

GUARD = "IF DB_NAME() <> N'AgentWorkflowsLab' THROW 52000, N'wrong database', 1; "

# One result row of run_ledger_begin_step starts with status ok and then the decision.
# The separator is a pipe (sqlcmd -s "|") or white space (the default output).
DECISION = re.compile(r"^\s*ok\s*[|\s]\s*(go|already_done|in_progress|stale)\b", re.M)

# Seconds after the start time that the gate waits for the callers to block.
GATE_WAIT_SECONDS = 15

CLEANUP = (
    "SET NOCOUNT ON; " + GUARD
    + "DELETE s FROM dbo.run_ledger_step AS s JOIN dbo.run_ledger_run AS r ON r.run_key = s.run_key "
    + "WHERE r.workflow_name = N'test-race'; "
    + "DELETE r FROM dbo.run_ledger_run AS r WHERE r.workflow_name = N'test-race';"
)


def run_query(runner: list[str], query: str) -> subprocess.Popen:
    argv = [part.replace("{query}", query) for part in runner]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def run_now(runner: list[str], query: str) -> str:
    proc = run_query(runner, query)
    out, _ = proc.communicate()
    if re.search(r"^Msg \d+", out, re.M) or proc.returncode != 0:
        raise RuntimeError("query failed:\n" + out.strip())
    return out


def one_round(runner: list[str], round_no: int, callers: int, lead_seconds: int) -> list[str]:
    problems: list[str] = []
    run_key = f"test-race-run-{round_no}"
    effect_key = f"test-race-effect-{round_no}"
    failed_claim = round_no % 2 == 1

    # Setup: a fresh run, and for odd rounds a claim that ended as failed.
    setup = (
        "SET NOCOUNT ON; " + GUARD
        + f"EXECUTE dbo.run_ledger_start_run @workflow_name = N'test-race', @run_key = N'{run_key}'; "
    )
    if failed_claim:
        setup += (
            f"EXECUTE dbo.run_ledger_begin_step @run_key = N'{run_key}', @step_name = N'race', @effect_key = N'{effect_key}'; "
            f"EXECUTE dbo.run_ledger_finish_step @run_key = N'{run_key}', @effect_key = N'{effect_key}', @attempt = 1, @step_status = 'failed'; "
        )
    setup += f"SELECT N'GO_AT=' + CONVERT(varchar(23), DATEADD(SECOND, {lead_seconds}, SYSUTCDATETIME()), 121);"
    match = re.search(r"GO_AT=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3})", run_now(runner, setup))
    if not match:
        return ["could not read the server clock"]
    go_at = match.group(1)

    # The race: every caller waits for the same moment on the server clock, then calls.
    # A start barrier with a date: the wait is a number of milliseconds, never a time
    # of day, so a caller that connects late skips the wait and cannot wrap to tomorrow.
    caller_query = (
        "SET NOCOUNT ON; " + GUARD
        + f"DECLARE @go_at datetime2(3) = '{go_at}'; "
        + "DECLARE @wait_ms integer = DATEDIFF(MILLISECOND, SYSUTCDATETIME(), @go_at); "
        + "IF @wait_ms <= 0 BEGIN PRINT N'LATE'; END "
        + "ELSE BEGIN DECLARE @delay varchar(12) = CONVERT(varchar(12), "
        + "DATEADD(MILLISECOND, @wait_ms, CONVERT(time(3), '00:00:00')), 114); WAITFOR DELAY @delay; END; "
        + f"EXECUTE dbo.run_ledger_begin_step @run_key = N'{run_key}', @step_name = N'race', @effect_key = N'{effect_key}';"
    )

    # The gate: hold a shared lock on the step table until every caller waits on it, then release all of
    # them at once. The chain from blocking_session_id back to @@SPID counts the requests
    # that wait on this session, which are the callers, because no other session touches
    # the step table. Measured on one server: with a direct count only, 2 of 8 callers
    # that waited on the gate showed another waiting caller as their blocker.
    gate_query = (
        "SET NOCOUNT ON; " + GUARD
        + f"DECLARE @go_at datetime2(3) = '{go_at}'; "
        + f"DECLARE @callers integer = {callers}, @blocked integer = 0, @rows bigint; "
        + f"DECLARE @give_up_at datetime2(3) = DATEADD(SECOND, {GATE_WAIT_SECONDS}, @go_at); "
        + "BEGIN TRANSACTION; "
        + "SELECT @rows = COUNT_BIG(*) FROM dbo.run_ledger_step AS s WITH (TABLOCK, HOLDLOCK); "
        + "WHILE @blocked < @callers AND SYSUTCDATETIME() < @give_up_at BEGIN "
        + ";WITH chain AS (SELECT r.session_id, 1 AS depth FROM sys.dm_exec_requests AS r "
        + "WHERE r.blocking_session_id = @@SPID "
        + "UNION ALL SELECT r.session_id, c.depth + 1 FROM sys.dm_exec_requests AS r "
        + "JOIN chain AS c ON r.blocking_session_id = c.session_id WHERE c.depth < 20) "
        + "SELECT @blocked = COUNT(DISTINCT c.session_id) FROM chain AS c WHERE c.session_id <> @@SPID; "
        + "IF @blocked < @callers WAITFOR DELAY '00:00:00.020'; END; "
        + "COMMIT TRANSACTION; "
        + "SELECT N'GATE_BLOCKED=' + CONVERT(nvarchar(10), @blocked);"
    )
    gate = run_query(runner, gate_query)
    procs = [run_query(runner, caller_query) for _ in range(callers)]
    decisions: list[str] = []
    late = 0
    for proc in procs:
        out, _ = proc.communicate()
        if re.search(r"^\s*LATE\s*$", out, re.M):
            late += 1
        found = DECISION.findall(out)
        if len(found) != 1:
            problems.append("a caller returned no decision: " + out.strip()[:300])
        else:
            decisions.append(found[0])

    gate_out, _ = gate.communicate()
    gate_match = re.search(r"GATE_BLOCKED=(\d+)", gate_out)
    if not gate_match:
        problems.append("the gate session failed: " + gate_out.strip()[:300])
    elif int(gate_match.group(1)) < callers:
        problems.append(
            f"only {gate_match.group(1)} of {callers} callers were blocked on the gate, "
            "so the calls were not shown to overlap: raise --lead-seconds"
        )

    if late:
        problems.append(f"{late} callers connected after the start time, so the round did not race: raise --lead-seconds")

    gos = decisions.count("go")
    if gos != 1:
        problems.append(f"{gos} callers got go, expected exactly 1 (decisions: {sorted(decisions)})")
    others = [d for d in decisions if d != "go"]
    if any(d != "in_progress" for d in others):
        problems.append(f"callers that did not get go must get in_progress, got {sorted(others)}")

    check = (
        "SET NOCOUNT ON; "
        "SELECT N'ROWS=' + CONVERT(nvarchar(10), COUNT_BIG(*)) + N' STATUS=' + ISNULL(MAX(s.status), N'none') "
        "+ N' ATTEMPTS=' + ISNULL(CONVERT(nvarchar(10), MAX(s.attempts)), N'none') "
        f"FROM dbo.run_ledger_step AS s WHERE s.effect_key = N'{effect_key}';"
    )
    expected_attempts = "2" if failed_claim else "1"
    rows = re.search(r"ROWS=(\d+) STATUS=(\w+) ATTEMPTS=(\w+)", run_now(runner, check))
    if not rows or (rows.group(1), rows.group(2), rows.group(3)) != ("1", "started", expected_attempts):
        problems.append(
            "the table does not hold exactly one started row for the key with attempts "
            + expected_attempts + (": " + rows.group(0) if rows else "")
        )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=os.environ.get("RUN_LEDGER_SERVER"), help="server name for sqlcmd -S (or RUN_LEDGER_SERVER)")
    parser.add_argument("--database", default="AgentWorkflowsLab", help="test database, which must be named AgentWorkflowsLab")
    parser.add_argument("--runner", default=os.environ.get("RUN_LEDGER_RUNNER"), help="command that runs one query, with {query} in it, instead of sqlcmd -E")
    parser.add_argument("--callers", type=int, default=8, help="sessions that race in each round")
    parser.add_argument("--rounds", type=int, default=6, help="rounds, even ones new keys, odd ones failed claims")
    parser.add_argument("--lead-seconds", type=int, default=6, help="time for every session to connect before the race")
    args = parser.parse_args()
    if args.callers < 2 or args.rounds < 1 or not 1 <= args.lead_seconds <= 3600:
        print("need --callers 2 or more, --rounds 1 or more, and --lead-seconds from 1 to 3600")
        return 2
    if args.runner:
        runner = shlex.split(args.runner)
        if not any("{query}" in part for part in runner):
            print("--runner must contain {query}")
            return 2
    elif args.server:
        runner = ["sqlcmd", "-S", args.server, "-d", args.database, "-E", "-b", "-h", "-1", "-W", "-s", "|", "-Q", "{query}"]
    else:
        print("give --server (or RUN_LEDGER_SERVER), or --runner (or RUN_LEDGER_RUNNER)")
        return 2

    try:
        run_now(runner, CLEANUP)
    except (RuntimeError, FileNotFoundError) as error:
        print("setup failed: " + str(error))
        return 1

    failed = False
    try:
        for round_no in range(args.rounds):
            try:
                problems = one_round(runner, round_no, args.callers, args.lead_seconds)
            except RuntimeError as error:
                problems = [str(error)]
            kind = "failed claim" if round_no % 2 == 1 else "new key"
            if problems:
                failed = True
                print(f"FAIL round {round_no} ({kind}): " + " | ".join(problems))
            else:
                print(f"PASS round {round_no} ({kind}): one go among {args.callers} callers, all {args.callers} held at the gate")
    finally:
        # The rounds leave running runs and started claims behind: remove them again.
        try:
            run_now(runner, CLEANUP)
        except (RuntimeError, FileNotFoundError) as error:
            print("cleanup after the last round failed: " + str(error))
            failed = True
    print("RACE TEST FAILED" if failed else "RACE TEST PASSED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
