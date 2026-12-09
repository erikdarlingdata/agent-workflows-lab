"""Event test for overnight-events-reader: a real deadlock and a real blocked process report.

One session cannot deadlock or block itself, so this test runs two sessions at once.
Python 3.9 or later, standard library only. It runs each query with sqlcmd, which
must be on the PATH, and it needs the server name:

    python components/overnight-events-reader/test_events.py --server <server>

or set the environment variable OVERNIGHT_EVENTS_SERVER instead of --server. The
login is Windows authentication (sqlcmd -E) and must be sysadmin on a test
instance. The database is AgentWorkflowsLab, and the test refuses any other name.

To use another login or driver, give --runner (or OVERNIGHT_EVENTS_RUNNER) instead:
a command line where {query} stands for the query text. The command must connect to
AgentWorkflowsLab, print the result rows of the query, and print an error message
for a query that fails. For example, with SQL authentication:

    python components/overnight-events-reader/test_events.py --runner "sqlcmd -S <server> -d AgentWorkflowsLab -U <login> -b -h -1 -W -Q {query}"

sqlcmd reads the password from the SQLCMDPASSWORD environment variable, so it is not
on the command line. The runner is split like a POSIX shell line (shlex), so a
backslash in it is an escape: in a Windows path or a named instance, double each
backslash, or put that part in single quotes.

Install overnight-events-reader first. The test changes the test instance and puts
it back at the end, also when it fails:
    tables dbo.oer_events_a, dbo.oer_events_b,     made and dropped (the & in the
    dbo.[oer_events_a&x] and dbo.[oer_events_b&x]  last two names makes a deadlock
                                                   event text that is not valid XML
                                                   on SQL Server 2022)
    table dbo.oer_events_release                   made and dropped (a row in it lets
                                                   the blocking session commit)
    session oer_events_blocked_process             made, started, dropped (its small
                                                   event files stay in the log folder)
    blocked process threshold (s)                  set to 5, then put back from
                                                   dbo.oer_events_saved_setting

It makes one deadlock between oer_events_a and oer_events_b, one between the two &
tables, and one block on oer_events_a, then calls the reader with
@blocked_process_session = oer_events_blocked_process until all three show up, so
another session that captures blocked process reports does not stop the test.
The block is checked in sys.dm_exec_requests (the blocker holds its lock, then the
second update waits on it) and is held until the reader returns the blocked process
report, for up to --block-wait-seconds (default 90), a deadline of its own. Then the
test releases the blocker and waits for the deadlocks: system_health writes its
events to file up to 120 seconds late, so that wait is up to --wait-seconds (default
240). When a wait runs out, the FAIL line carries the blocked process threshold and
the count of events by name in the oer_events_blocked_process files. The reader must
return ok for deadlocks, with the plain
deadlock parsed as a graph of two processes and one victim, and the deadlock on the &
tables listed. Whether that one is valid XML on this build is read from the
system_health files with TRY_CONVERT(xml, ...), not from what the reader returns. When
it is not valid XML, the reader must list it with its event text and NULL counts, and
the reason must count it; a build that writes it as valid XML gets a NOTE line. A
second NOTE line says when this build returns every deadlock of the test also through
a timestamp_utc filter pushed into the file read. Blocked process reports must be ok,
with a parsed report on the blocked session that names both sessions and a block of
at least 5 seconds. The blocked session is an update, so it waits also when the
database reads row versions. A part that says error ends the wait. Then a read with
@since set just before the call, after every event the test made, must give both
event parts empty with no events, and the rows output must hold the four part rows.
That window starts at least 5 seconds (one blocked process threshold interval) after
the block ended (#623): the monitor can report the block in the same moment the test
releases it, and the time of an event runs a fraction of a second ahead of the server
clock that @since comes from, so a window that starts right after the block can still
hold that last report. When that window is not empty, the FAIL line lists every blocked
process report of the session with its own event time and whether it is in the window.
The exit code is 0 only when every check passed.
"""

import argparse
import datetime
import os
import re
import shlex
import subprocess
import sys
import time

GUARD = "IF DB_NAME() <> N'AgentWorkflowsLab' THROW 52000, N'wrong database', 1; "

# How long after the block ended the window of the last check starts (#623). It is one blocked process
# threshold interval: the monitor loop that reports a block runs every interval, so one more full
# interval after the end of the block means no report of it is still on its way. It also covers the
# gap between an event's own time and SYSUTCDATETIME(), which the time of @since comes from.
AFTER_SETTLE_SECONDS = 5

SETUP = GUARD + """
SET NOCOUNT ON;
IF OBJECT_ID(N'dbo.overnight_events_reader', N'P') IS NULL THROW 52001, N'install overnight-events-reader first', 1;
IF ISNULL(IS_SRVROLEMEMBER(N'sysadmin'), 0) <> 1 THROW 52002, N'the test needs sysadmin on a test instance', 1;
IF OBJECT_ID(N'dbo.oer_events_saved_setting', N'U') IS NULL
    CREATE TABLE dbo.oer_events_saved_setting (name sysname NOT NULL PRIMARY KEY, value_in_use integer NOT NULL);
IF NOT EXISTS (SELECT 1/0 FROM dbo.oer_events_saved_setting AS s)
    INSERT INTO dbo.oer_events_saved_setting (name, value_in_use)
    SELECT name = c.name, value_in_use = CONVERT(integer, c.value_in_use)
    FROM sys.configurations AS c
    WHERE c.name IN (N'show advanced options', N'blocked process threshold (s)');
DROP TABLE IF EXISTS dbo.oer_events_a;
DROP TABLE IF EXISTS dbo.oer_events_b;
DROP TABLE IF EXISTS dbo.[oer_events_a&x];
DROP TABLE IF EXISTS dbo.[oer_events_b&x];
CREATE TABLE dbo.oer_events_a (id integer NOT NULL PRIMARY KEY, v integer NOT NULL);
CREATE TABLE dbo.oer_events_b (id integer NOT NULL PRIMARY KEY, v integer NOT NULL);
CREATE TABLE dbo.[oer_events_a&x] (id integer NOT NULL PRIMARY KEY, v integer NOT NULL);
CREATE TABLE dbo.[oer_events_b&x] (id integer NOT NULL PRIMARY KEY, v integer NOT NULL);
DROP TABLE IF EXISTS dbo.oer_events_release;
CREATE TABLE dbo.oer_events_release (id integer NOT NULL PRIMARY KEY);
INSERT INTO dbo.oer_events_a (id, v) VALUES (1, 0);
INSERT INTO dbo.oer_events_b (id, v) VALUES (1, 0);
INSERT INTO dbo.[oer_events_a&x] (id, v) VALUES (1, 0);
INSERT INTO dbo.[oer_events_b&x] (id, v) VALUES (1, 0);
IF EXISTS (SELECT 1/0 FROM sys.server_event_sessions AS s WHERE s.name = N'oer_events_blocked_process')
    DROP EVENT SESSION oer_events_blocked_process ON SERVER;
CREATE EVENT SESSION oer_events_blocked_process ON SERVER
    ADD EVENT sqlserver.blocked_process_report
    ADD TARGET package0.event_file (SET filename = N'oer_events_blocked_process.xel', max_file_size = 5, max_rollover_files = 2)
    WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);
ALTER EVENT SESSION oer_events_blocked_process ON SERVER STATE = START;
EXECUTE sys.sp_configure N'show advanced options', 1;
RECONFIGURE;
EXECUTE sys.sp_configure N'blocked process threshold (s)', 5;
RECONFIGURE;
WAITFOR DELAY '00:00:02';
SELECT since = N'SINCE=' + CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N'Z';
"""

CLEANUP = GUARD + """
SET NOCOUNT ON;
IF EXISTS (SELECT 1/0 FROM sys.dm_xe_sessions AS s WHERE s.name = N'oer_events_blocked_process')
    ALTER EVENT SESSION oer_events_blocked_process ON SERVER STATE = STOP;
IF EXISTS (SELECT 1/0 FROM sys.server_event_sessions AS s WHERE s.name = N'oer_events_blocked_process')
    DROP EVENT SESSION oer_events_blocked_process ON SERVER;
DROP TABLE IF EXISTS dbo.oer_events_a;
DROP TABLE IF EXISTS dbo.oer_events_b;
DROP TABLE IF EXISTS dbo.[oer_events_a&x];
DROP TABLE IF EXISTS dbo.[oer_events_b&x];
DROP TABLE IF EXISTS dbo.oer_events_release;
DECLARE @advanced integer = NULL, @threshold integer = NULL;
IF OBJECT_ID(N'dbo.oer_events_saved_setting', N'U') IS NOT NULL
BEGIN
    SELECT
        @advanced = MAX(CASE WHEN s.name = N'show advanced options' THEN s.value_in_use END),
        @threshold = MAX(CASE WHEN s.name = N'blocked process threshold (s)' THEN s.value_in_use END)
    FROM dbo.oer_events_saved_setting AS s;
    IF @threshold IS NOT NULL
    BEGIN
        EXECUTE sys.sp_configure N'show advanced options', 1;
        RECONFIGURE;
        EXECUTE sys.sp_configure N'blocked process threshold (s)', @threshold;
        RECONFIGURE;
    END;
    IF @advanced IS NOT NULL
    BEGIN
        EXECUTE sys.sp_configure N'show advanced options', @advanced;
        RECONFIGURE;
    END;
    DROP TABLE dbo.oer_events_saved_setting;
END;
SELECT cleaned = N'CLEANED';
"""

def deadlock_pair(a, b):
    """The two sessions of one deadlock between tables a and b."""
    first = GUARD + (
        "SET NOCOUNT ON; SELECT N'STARTED=' + CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N'Z'; BEGIN TRANSACTION; UPDATE a SET a.v = a.v + 1 FROM dbo.%s AS a; "
        "WAITFOR DELAY '00:00:03'; UPDATE b SET b.v = b.v + 1 FROM dbo.%s AS b; COMMIT TRANSACTION;" % (a, b)
    )
    second = GUARD + (
        "SET NOCOUNT ON; SELECT N'STARTED=' + CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N'Z'; BEGIN TRANSACTION; UPDATE b SET b.v = b.v + 1 FROM dbo.%s AS b; "
        "WAITFOR DELAY '00:00:03'; UPDATE a SET a.v = a.v + 1 FROM dbo.%s AS a; COMMIT TRANSACTION;" % (b, a)
    )
    return first, second


# one deadlock on plain names, whose graph is valid XML, and one on names with &
DEADLOCKS = [
    ("oer_events_a and oer_events_b", deadlock_pair("oer_events_a", "oer_events_b")),
    ("the & tables", deadlock_pair("[oer_events_a&x]", "[oer_events_b&x]")),
]
# The blocker holds its lock until a row is in dbo.oer_events_release (#565), so the block lasts
# until the test has read the report, not for a fixed time. The 150 seconds is only a stop for a
# test that died, and is longer than every wait of the test.
BLOCKER = GUARD + (
    "SET NOCOUNT ON; DECLARE @until datetime2(0) = DATEADD(SECOND, 150, SYSUTCDATETIME()); "
    "BEGIN TRANSACTION; UPDATE a SET a.v = a.v + 1 /* oer-events blocker */ FROM dbo.oer_events_a AS a; "
    "WHILE NOT EXISTS (SELECT 1/0 FROM dbo.oer_events_release AS r WITH (NOLOCK)) AND SYSUTCDATETIME() < @until "
    "WAITFOR DELAY '00:00:01'; COMMIT TRANSACTION;"
)
RELEASE = GUARD + (
    "SET NOCOUNT ON; IF NOT EXISTS (SELECT 1/0 FROM dbo.oer_events_release AS r WITH (NOLOCK)) "
    "INSERT INTO dbo.oer_events_release (id) VALUES (1);"
)
BLOCKED = GUARD + "SET NOCOUNT ON; UPDATE a SET a.v = a.v + 1 /* oer-events blocked writer */ FROM dbo.oer_events_a AS a;"

# dl_clean: the plain deadlock, parsed, with its counts. dl_amp: the & deadlock, listed
# either way. dl_amp_unparsed: the & deadlock as text with NULL counts. dl_reason_counts:
# 1 when the reason ends with the count of the events that are not valid XML.
# bp_match: the report on the blocked writer, parsed.
READ = GUARD + """
SET NOCOUNT ON;
DECLARE @r nvarchar(max) = NULL, @unparsed bigint = NULL;
EXECUTE dbo.overnight_events_reader @since = N'{since}', @blocked_process_session = N'oer_events_blocked_process', @output = 'none', @result_json = @r OUTPUT;
SELECT @unparsed = COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.deadlocks.events') WITH (v integer '$.victim_count', p integer '$.process_count') AS e WHERE e.v IS NULL AND e.p IS NULL;
SELECT result = N'RESULT'
    + N' dl_status=' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'null')
    + N' dl_clean=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.deadlocks.events')
        WITH (g nvarchar(max) '$.deadlock_graph', v integer '$.victim_count', p integer '$.process_count', d nvarchar(max) '$.database_names') AS e
        WHERE e.g LIKE N'%oer[_]events[_]a AS a%' AND e.g LIKE N'%oer[_]events[_]b AS b%'
        AND e.v = 1 AND e.p = 2 AND e.d LIKE N'%AgentWorkflowsLab%'))
    + N' dl_amp=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.deadlocks.events')
        WITH (g nvarchar(max) '$.deadlock_graph') AS e
        WHERE e.g LIKE N'%oer[_]events[_]a&%' AND e.g LIKE N'%oer[_]events[_]b&%'))
    + N' dl_amp_unparsed=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.deadlocks.events')
        WITH (g nvarchar(max) '$.deadlock_graph', v integer '$.victim_count', p integer '$.process_count', d nvarchar(max) '$.database_names') AS e
        WHERE e.g LIKE N'%oer[_]events[_]a&%' AND e.g LIKE N'%oer[_]events[_]b&%'
        AND e.v IS NULL AND e.p IS NULL AND e.d IS NULL AND e.g LIKE N'<event %'))
    + N' dl_reason_counts=' + CASE
        WHEN JSON_VALUE(@r, '$.parts.deadlocks.reason') LIKE N'%. ' + CONVERT(nvarchar(20), @unparsed)
            + N' of them are not valid XML, so they are listed with the event text in deadlock[_]graph and NULL counts.'
        THEN N'1' ELSE N'0' END
    + N' bp_status=' + ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'null')
    + N' bp_match=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.blocked_process_reports.events')
        WITH (rep nvarchar(max) '$.report', ms bigint '$.blocked_ms', db sysname '$.database_name',
              blocked integer '$.blocked_spid', blocking integer '$.blocking_spid') AS e
        WHERE e.rep LIKE N'%oer-events blocked writer%'
        AND e.ms >= 5000 AND e.db = N'AgentWorkflowsLab' AND e.blocked IS NOT NULL AND e.blocking IS NOT NULL AND e.blocked <> e.blocking))
    + N' end';
"""

# What this build does with the event files, read from system_health itself and not through the
# reader: amp_events, the deadlocks on the & tables; amp_not_xml, those that TRY_CONVERT(xml, ...)
# cannot read; converted and pushed, the test's deadlocks found with the time filter on a
# converted timestamp_utc and with the filter on timestamp_utc itself, which is pushed into the
# file read.
BUILD = GUARD + """
SET NOCOUNT ON;
SET QUOTED_IDENTIFIER ON;
DECLARE @file nvarchar(400) = NULL, @pattern nvarchar(400) = NULL, @since_utc datetime2(3) = CONVERT(datetime2(3), LEFT(N'{since}', 23), 126);
SELECT @file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
FROM sys.dm_xe_sessions AS s
JOIN sys.dm_xe_session_targets AS t ON t.event_session_address = s.address
WHERE s.name = N'system_health' AND t.target_name = N'event_file';
SELECT @pattern = LEFT(@file, LEN(@file) - CHARINDEX(N'_', REVERSE(@file))) + N'_*.xel';
SELECT result = N'BUILD'
    + N' version=' + CONVERT(nvarchar(128), SERVERPROPERTY('ProductVersion'))
    + N' amp_events=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f
        WHERE f.object_name = N'xml_deadlock_report' AND CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc
        AND f.event_data LIKE N'%oer[_]events[_]a&%' AND f.event_data LIKE N'%oer[_]events[_]b&%'))
    + N' amp_not_xml=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f
        WHERE f.object_name = N'xml_deadlock_report' AND CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc
        AND f.event_data LIKE N'%oer[_]events[_]a&%' AND f.event_data LIKE N'%oer[_]events[_]b&%'
        AND TRY_CONVERT(xml, f.event_data) IS NULL))
    + N' converted=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f
        WHERE f.object_name = N'xml_deadlock_report' AND CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc
        AND f.event_data LIKE N'%oer[_]events[_]%'))
    + N' pushed=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f
        WHERE f.object_name = N'xml_deadlock_report' AND f.timestamp_utc >= @since_utc
        AND f.event_data LIKE N'%oer[_]events[_]%'))
    + N' end';
"""

# A window that starts just before the call, after every event the test made, holds none of them
AFTER = GUARD + """
SET NOCOUNT ON;
DECLARE @r nvarchar(max) = NULL, @after nvarchar(40) = NULL;
SELECT @after = CONVERT(nvarchar(30), CONVERT(datetime2(3), SYSUTCDATETIME()), 126) + N'Z';
EXECUTE dbo.overnight_events_reader @since = @after, @blocked_process_session = N'oer_events_blocked_process', @output = 'none', @result_json = @r OUTPUT;
SELECT result = N'RESULT'
    + N' since=' + @after
    + N' dl_status=' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'null')
    + N' dl_found=' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.events_found'), N'null')
    + N' dl_events=' + CONVERT(nvarchar(20), (SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.deadlocks.events') AS e))
    + N' bp_status=' + ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'null')
    + N' bp_found=' + ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'), N'null')
    + N' bp_events=' + CONVERT(nvarchar(20), (SELECT COUNT_BIG(*) FROM OPENJSON(@r, '$.parts.blocked_process_reports.events') AS e))
    + N' end';
"""

# Every blocked process report the session holds since the start of the test, for the FAIL line of the
# window after the events (#623): the event's own time, whether it is in the window (late=1), the
# monitor loop that wrote it, the two sessions, how long the blocked one had waited, and whether the
# statements are the ones this test runs. Rows are short because sqlcmd cuts a wide text column.
AFTERDIAG = GUARD + """
SET NOCOUNT ON;
SET QUOTED_IDENTIFIER ON;
DECLARE @since datetime2(3) = CONVERT(datetime2(3), LEFT(N'{since}', 23), 126),
        @after datetime2(3) = CONVERT(datetime2(3), LEFT(N'{after}', 23), 126),
        @file nvarchar(400) = NULL, @pattern nvarchar(400) = NULL;
SELECT @file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
FROM sys.dm_xe_sessions AS s
JOIN sys.dm_xe_session_targets AS t ON t.event_session_address = s.address
WHERE s.name = N'oer_events_blocked_process' AND t.target_name = N'event_file';
IF @file IS NULL OR CHARINDEX(N'_', REVERSE(@file)) = 0
BEGIN
    SELECT line = N'no blocked process session file';
    RETURN;
END;
SELECT @pattern = LEFT(@file, LEN(@file) - CHARINDEX(N'_', REVERSE(@file))) + N'_*.xel';
SELECT line = CONVERT(nvarchar(300), N'now=' + CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N' after=' + CONVERT(nvarchar(30), @after, 126));
SELECT line = CONVERT(nvarchar(300), N'report time=' + CONVERT(nvarchar(30), CONVERT(datetime2(3), e.timestamp_utc), 126)
    + N' late=' + CASE WHEN CONVERT(datetime2(3), e.timestamp_utc) >= @after THEN N'1' ELSE N'0' END
    + N' loop=' + ISNULL(r.monitor_loop, N'null')
    + N' blocked=' + ISNULL(r.blocked_spid, N'null')
    + N' blocking=' + ISNULL(r.blocking_spid, N'null')
    + N' waited_ms=' + ISNULL(r.waittime, N'null')
    + N' test_writer=' + CASE WHEN r.blocked_text LIKE N'%oer-events blocked writer%' THEN N'1' ELSE N'0' END
    + N' test_blocker=' + CASE WHEN r.blocking_text LIKE N'%oer-events blocker%' THEN N'1' ELSE N'0' END
    + N' blocked_text=' + ISNULL(REPLACE(REPLACE(SUBSTRING(r.blocked_text, CHARINDEX(N'UPDATE', r.blocked_text), 60), CHAR(10), N' '), CHAR(13), N' '), N'null'))
FROM (
    SELECT f.timestamp_utc, x = TRY_CONVERT(xml, f.event_data)
    FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f
    WHERE f.object_name = N'blocked_process_report'
) AS e
CROSS APPLY (
    SELECT
        monitor_loop = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/@monitorLoop)[1]', 'nvarchar(20)'),
        blocked_spid = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocked-process/process/@spid)[1]', 'nvarchar(20)'),
        blocking_spid = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocking-process/process/@spid)[1]', 'nvarchar(20)'),
        waittime = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocked-process/process/@waittime)[1]', 'nvarchar(20)'),
        blocked_text = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocked-process/process/inputbuf)[1]', 'nvarchar(1000)'),
        blocking_text = e.x.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocking-process/process/inputbuf)[1]', 'nvarchar(1000)')
) AS r
WHERE CONVERT(datetime2(3), e.timestamp_utc) >= @since
ORDER BY e.timestamp_utc;
"""

# blocker_holding: the blocker is past its update and waits for the release. blocked_waiting: the
# second update waits on a lock. Each request is read from another session, so this query does not count itself.
BLOCKSTATE = GUARD + """
SET NOCOUNT ON;
SELECT result = N'BLOCKSTATE'
    + N' blocker_holding=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.dm_exec_requests AS r
        CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) AS t
        WHERE r.session_id <> @@SPID AND r.wait_type = N'WAITFOR' AND t.text LIKE N'%oer-events blocker%'))
    + N' blocked_waiting=' + CONVERT(nvarchar(20), (
        SELECT COUNT_BIG(*) FROM sys.dm_exec_requests AS r
        CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) AS t
        WHERE r.session_id <> @@SPID AND r.blocking_session_id > 0 AND t.text LIKE N'%oer-events blocked writer%'))
    + N' end';
"""

# What the blocked process session holds, for a timeout: the threshold in effect and the events by name
# sqlcmd starts a session with QUOTED_IDENTIFIER OFF and the XML method below needs it ON, so the
# query sets it first: with it OFF the query failed with Msg 1934 and a FAIL line carried no
# diagnostics at all (#707).
DIAG = GUARD + """
SET NOCOUNT ON;
SET QUOTED_IDENTIFIER ON;
DECLARE @file nvarchar(400) = NULL, @pattern nvarchar(400) = NULL, @names nvarchar(max) = NULL;
SELECT @file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
FROM sys.dm_xe_sessions AS s
JOIN sys.dm_xe_session_targets AS t ON t.event_session_address = s.address
WHERE s.name = N'oer_events_blocked_process' AND t.target_name = N'event_file';
IF @file IS NOT NULL AND CHARINDEX(N'_', REVERSE(@file)) > 0
BEGIN
    SELECT @pattern = LEFT(@file, LEN(@file) - CHARINDEX(N'_', REVERSE(@file))) + N'_*.xel';
    SELECT @names = STRING_AGG(CONVERT(nvarchar(max), x.object_name + N':' + CONVERT(nvarchar(20), x.n)), N',')
    FROM (SELECT f.object_name, n = COUNT_BIG(*) FROM sys.fn_xe_file_target_read_file(@pattern, NULL, NULL, NULL) AS f GROUP BY f.object_name) AS x;
END;
SELECT result = N'DIAG'
    + N' threshold_s=' + ISNULL((SELECT CONVERT(nvarchar(20), c.value_in_use) FROM sys.configurations AS c WHERE c.name = N'blocked process threshold (s)'), N'unknown')
    + N' session_running=' + CONVERT(nvarchar(20), (SELECT COUNT_BIG(*) FROM sys.dm_xe_sessions AS s WHERE s.name = N'oer_events_blocked_process'))
    + N' events_by_name=' + CASE WHEN @pattern IS NULL THEN N'no event file' WHEN @names IS NULL THEN N'none' ELSE @names END
    + N' end';
"""

ROWS = GUARD + "SET NOCOUNT ON; EXECUTE dbo.overnight_events_reader @since = N'{since}', @blocked_process_session = N'oer_events_blocked_process', @output = 'rows';"


def start(runner, query):
    argv = [part.replace("{query}", query) for part in runner]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


def session_gap(outputs):
    """Seconds between the two sessions' own start times (the STARTED= line of each output), or a word when one is missing."""
    stamps = []
    for out in outputs:
        match = re.search(r"STARTED=(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?Z", out)
        if not match:
            return "unknown (a session printed no start time)"
        year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
        fraction = float("0." + match.group(7)) if match.group(7) else 0.0
        stamps.append(datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc).timestamp() + fraction)
    return "%.1f" % (stamps[1] - stamps[0])


def run_now(runner, query):
    proc = start(runner, query)
    out, _ = proc.communicate()
    if re.search(r"^Msg \d+", out, re.M) or proc.returncode != 0:
        raise RuntimeError("query failed:\n" + out.strip()[:2000])
    return out


def fields_of(out, marker):
    return dict(re.findall(r"(\w+)=(\S+)", out.split(marker, 1)[-1]))


def deadlocks_ok(fields):
    return fields.get("dl_status") == "ok" and int(fields.get("dl_clean", "0")) >= 1 and int(fields.get("dl_amp", "0")) >= 1


def report_ok(fields):
    return fields.get("bp_status") == "ok" and int(fields.get("bp_match", "0")) >= 1


def wait_for_state(runner, field, seconds):
    """Poll BLOCKSTATE every second until field is at least 1, for at most the given seconds. Returns (reached, last output)."""
    deadline = time.time() + seconds
    last = ""
    while True:
        last = run_now(runner, BLOCKSTATE)
        if int(fields_of(last, "BLOCKSTATE").get(field, "0")) >= 1:
            return True, last
        if time.time() >= deadline:
            return False, last
        time.sleep(1)


def diagnostics(runner):
    """The blocked process threshold and the events by name in the session, for a FAIL line. Never raises."""
    try:
        return run_now(runner, DIAG).strip()[:500]
    except (RuntimeError, OSError) as error:
        return "DIAG query failed: " + str(error)[:300]


def after_diagnostics(runner, since, after):
    """The blocked process reports of the session with their own times and whether each is in the window after the events, for a FAIL line. Never raises."""
    try:
        out = run_now(runner, AFTERDIAG.replace("{since}", since).replace("{after}", after))
        return " / ".join(line.strip() for line in out.splitlines() if line.strip())[:1500]
    except (RuntimeError, OSError) as error:
        return "AFTERDIAG query failed: " + str(error)[:300]


def release_blockers(runner, procs):
    """Let the blocker commit, and wait for both sessions to end, so the cleanup is not blocked by them."""
    try:
        run_now(runner, RELEASE)
    except (RuntimeError, OSError):
        pass
    for proc in procs:
        if proc is not None:
            try:
                proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=os.environ.get("OVERNIGHT_EVENTS_SERVER"), help="server name for sqlcmd -S (or OVERNIGHT_EVENTS_SERVER)")
    parser.add_argument("--runner", default=os.environ.get("OVERNIGHT_EVENTS_RUNNER"), help="command that runs one query, with {query} in it, instead of sqlcmd -E")
    parser.add_argument("--wait-seconds", type=int, default=240, help="how long to wait for the events to reach the files")
    parser.add_argument("--block-wait-seconds", type=int, default=90, help="how long to hold the block while waiting for the blocked process report")
    args = parser.parse_args()
    if args.runner:
        runner = shlex.split(args.runner)
        if not any("{query}" in part for part in runner):
            print("--runner must contain {query}")
            return 2
    elif args.server:
        runner = ["sqlcmd", "-S", args.server, "-d", "AgentWorkflowsLab", "-E", "-b", "-h", "-1", "-W", "-Q", "{query}"]
    else:
        print("give --server (or OVERNIGHT_EVENTS_SERVER), or --runner (or OVERNIGHT_EVENTS_RUNNER)")
        return 2
    if not 30 <= args.wait_seconds <= 1800:
        print("--wait-seconds must be from 30 to 1800")
        return 2
    if not 30 <= args.block_wait_seconds <= 120:
        print("--block-wait-seconds must be from 30 to 120")
        return 2

    problems = []
    blocker = None
    blocked = None
    try:
        match = re.search(r"SINCE=(\S+Z)", run_now(runner, SETUP))
        if not match:
            raise RuntimeError("setup did not print the start time")
        since = match.group(1)

        for name, (first_query, second_query) in DEADLOCKS:
            # A FAIL line carries three figures (#707). The seconds the pair ran, by the monotonic clock
            # and by the wall clock: each session waits 3 seconds between its two updates, so a pair that
            # ran for less than 3 seconds had its waits cut short, and two figures that disagree by more
            # than about half a second mean the wall clock stepped. And the gap between the two sessions'
            # start times, each read inside its own session by its first statement (SYSUTCDATETIME), so
            # it shows a second login that was slow. The gap between the two Popen calls is fixed at
            # about 1 second by the sleep below and shows nothing.
            began = time.monotonic()
            began_wall = time.time()
            first = start(runner, first_query)
            time.sleep(1)
            second = start(runner, second_query)
            outputs = [first.communicate()[0], second.communicate()[0]]
            ended = time.monotonic()
            ended_wall = time.time()
            victims = sum(1 for out in outputs if re.search(r"Msg 1205\b", out))
            if victims != 1:
                problems.append("the deadlock on %s did not happen: %d victims, expected 1 (both sessions together ran %.1f seconds by the monotonic clock and %.1f seconds by the wall clock, the second session started %s seconds after the first by their own start times): %s"
                                % (name, victims, ended - began, ended_wall - began_wall, session_gap(outputs), " | ".join(o.strip()[:300] for o in outputs)))
            else:
                print("PASS deadlock on %s made: one session was chosen as the victim (error 1205)" % name)

        # The block is made in steps that are each checked on the server (#565): a fixed pause
        # before the second update does not say that the blocker got its lock first.
        blocker = start(runner, BLOCKER)
        holding, state = wait_for_state(runner, "blocker_holding", 30)
        waiting = False
        if holding:
            blocked = start(runner, BLOCKED)
            waiting, state = wait_for_state(runner, "blocked_waiting", 30)
        if not holding:
            problems.append("the blocker did not take its lock within 30 seconds: %s | %s" % (state.strip()[:200], diagnostics(runner)))
        elif not waiting:
            problems.append("the second update did not wait on the blocker within 30 seconds: %s | %s" % (state.strip()[:200], diagnostics(runner)))
        else:
            print("PASS block made: the blocker holds its lock and the second update waits for it (read from sys.dm_exec_requests)")

        # hold the block until the reader returns the report, with a deadline of its own
        bp_seen = False
        if waiting:
            bp_deadline = time.time() + args.block_wait_seconds
            while True:
                last = run_now(runner, READ.replace("{since}", since))
                fields = fields_of(last, "RESULT")
                if report_ok(fields):
                    bp_seen = True
                    break
                if fields.get("bp_status") == "error" or time.time() >= bp_deadline:
                    break
                time.sleep(5)
            if not bp_seen:
                problems.append("the reader did not return the blocked process report within %d seconds while the block was held, last read: %s | %s" % (args.block_wait_seconds, last.strip()[:300], diagnostics(runner)))
        release_blockers(runner, [blocker, blocked])
        block_ended = time.time()
        if holding and waiting and (blocker.returncode != 0 or blocked.returncode != 0):
            problems.append("the block did not finish cleanly after the release")

        deadline = time.time() + args.wait_seconds
        fields = {}
        found = False
        parts = (("deadlock", "dl_status"), ("blocked process", "bp_status"))
        while time.time() < deadline:
            last = run_now(runner, READ.replace("{since}", since))
            fields = fields_of(last, "RESULT")
            # a report that was not read while the block was held is already a FAIL: wait for the deadlocks only
            if deadlocks_ok(fields) and (report_ok(fields) or not bp_seen):
                found = report_ok(fields)
                break
            # an error does not go away by waiting, such as an event that is not valid XML
            if any(fields.get(key) == "error" for _, key in parts):
                break
            time.sleep(5)
        errors = [name for name, key in parts if fields.get(key) == "error"]

        # the build is decided from the event files, never from what the reader returns
        build_out = run_now(runner, BUILD.replace("{since}", since))
        build = dict(re.findall(r"(\w+)=(\S+)", build_out.split("BUILD", 1)[-1]))
        version = build.get("version", "unknown")
        amp_events = int(build.get("amp_events", "0"))
        amp_not_xml = int(build.get("amp_not_xml", "0"))
        print(build_out.strip())
        if amp_events >= 1 and amp_not_xml == 0:
            print("NOTE build %s writes the deadlock on the & tables as valid XML, so the path for an event that is not valid XML is not reached here: " % version + build_out.strip())
        if int(build.get("converted", "0")) >= 1 and int(build.get("pushed", "0")) >= int(build.get("converted", "0")):
            print("NOTE build %s returns every deadlock of the test also through a timestamp_utc filter pushed into the file read: " % version + build_out.strip())

        if found:
            print("PASS the reader returns both deadlocks and the blocked process report, the plain deadlock and the report parsed: " + last.strip())
            if amp_events < 1:
                problems.append("the deadlock on the & tables is not in the system_health files, so this build cannot be told: " + build_out.strip()[:500])
            elif amp_not_xml >= 1:
                if int(fields.get("dl_amp_unparsed", "0")) < 1:
                    problems.append("the deadlock on the & tables is not valid XML on build %s, and the reader does not list it with its event text and NULL counts, last read: %s" % (version, last.strip()[:500]))
                if fields.get("dl_reason_counts") != "1":
                    problems.append("the deadlock reason does not count the events that are not valid XML, last read: " + last.strip()[:500])
                if int(fields.get("dl_amp_unparsed", "0")) >= 1 and fields.get("dl_reason_counts") == "1":
                    print("PASS the deadlock on the & tables is not valid XML on build %s: it is listed with its text and NULL counts, and the reason counts it" % version)
            # the window starts one threshold interval after the block ended (#623): the last report of
            # the block can carry an event time later than the server clock at the moment the block ended
            settle = block_ended + AFTER_SETTLE_SECONDS - time.time()
            if settle > 0:
                time.sleep(settle)
            after_out = run_now(runner, AFTER)
            after = dict(re.findall(r"(\w+)=(\S+)", after_out.split("RESULT", 1)[-1]))
            expected = {"dl_status": "empty", "dl_found": "0", "dl_events": "0", "bp_status": "empty", "bp_found": "0", "bp_events": "0"}
            if all(after.get(key) == value for key, value in expected.items()):
                print("PASS a window that starts after the events holds no deadlock and no blocked process report, and both parts are empty: " + after_out.strip())
            else:
                problems.append("the window after the events is not empty with no events in both parts, so the reader does not filter on @since: " + after_out.strip()[:500]
                                + " | seconds from the end of the block to the start of the window: %.1f | %s" % (time.time() - block_ended, after_diagnostics(runner, since, after.get("since", since))))
        elif not bp_seen and deadlocks_ok(fields):
            pass  # the missing report is already in problems, with what the session holds
        elif errors:
            for name in errors:
                problems.append("the %s part is error, not ok: an event that is not valid XML must be listed with its text, last read: %s" % (name, last.strip()[:500]))
        else:
            problems.append("the reader did not return the events within %d seconds (the plain deadlock parsed with its counts, the deadlock on the & tables, and the blocked process report parsed), last read: %s" % (args.wait_seconds, last.strip()[:500]) + " | " + diagnostics(runner))

        rows = run_now(runner, ROWS.replace("{since}", since))
        missing = [name for name in ("overall", "deadlocks", "blocked_process_reports", "failed_jobs") if not re.search(r"^\s*" + name + r"\b", rows, re.M)]
        if missing:
            problems.append("the rows output lacks the part rows " + ", ".join(missing))
        else:
            print("PASS the rows output holds the overall row and the three part rows")
    except (RuntimeError, OSError) as error:
        problems.append(str(error))
    finally:
        # a blocker still holding its lock would block the cleanup, which drops its table
        release_blockers(runner, [blocker, blocked])
        try:
            run_now(runner, CLEANUP)
        except (RuntimeError, OSError) as error:
            problems.append("cleanup failed: " + str(error))

    for problem in problems:
        print("FAIL " + problem)
    print("EVENT TEST FAILED" if problems else "EVENT TEST PASSED")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
