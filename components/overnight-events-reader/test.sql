/*
Test for overnight-events-reader. Run it after install.sql, in the database named
AgentWorkflowsLab, as a sysadmin of a test instance, with SQL Server Agent
running. It refuses any other database name.

It changes the test instance while it runs, and puts every change back at the
end, also when a case fails:
    jobs named oer-test-...           made, run and deleted with their history
                                      (five of them get history rows that the
                                      test writes into msdb.dbo.sysjobhistory,
                                      and case 32 keeps a scratch table
                                      dbo.oer_test_history_kept, dropped at the
                                      end)
    sessions oer_test_dropped_events  made, started, dropped (case 17), and
    and oer_test_dropped_buffers      their small event files stay in the log
                                      folder as well
    session oer_test_blocked_process  made, started, dropped (its small event
                                      files stay in the log folder, because
                                      T-SQL cannot delete files)
    login oer_test_reader             made with a password that nobody sees, and
                                      its users in msdb and here, then dropped
    blocked process threshold (s)     and show advanced options: the values it
                                      found are saved in dbo.oer_test_saved_setting,
                                      put back, and the table is dropped. A run that
                                      died leaves them there, and the next run puts
                                      them back first.

Every check raises an error, number 51000 or more, that names the case. With
sqlcmd -b the exit code is not 0. The last line it prints is ALL CASES PASSED,
or ALL CASES PASSED, 1 SKIPPED (or more) when a case cannot run on this
instance and prints a SKIP line that says why: case 2 when something else on
the instance sets blocked process threshold (s) back while the test runs,
case 6 and case 12 when the server reaches back too far. If that line is
missing, the test failed. Every value is read with JSON_VALUE
and ISNULL, so a missing key fails the check and never passes it.

The real deadlock and the real blocked process report need two sessions at once,
so they are in test_events.py.

sqlcmd starts a session with QUOTED_IDENTIFIER OFF, and the XML methods below need
it ON, so the script sets it first, also when it runs in a session of its own.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT ON;

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    THROW 51001, N'test.sql runs only in a database named AgentWorkflowsLab.', 1;
END;

IF OBJECT_ID(N'dbo.overnight_events_reader', N'P') IS NULL
BEGIN
    THROW 51002, N'overnight-events-reader is not installed. Run install.sql first.', 1;
END;

IF ISNULL(IS_SRVROLEMEMBER(N'sysadmin'), 0) <> 1
BEGIN
    THROW 51003, N'test.sql needs sysadmin on a test instance: it makes jobs, a session and a login, and changes a server option.', 1;
END;

IF OBJECT_ID(N'dbo.oer_test_saved_setting', N'U') IS NULL
BEGIN
    CREATE TABLE
        dbo.oer_test_saved_setting
    (
        name sysname NOT NULL PRIMARY KEY,
        value_in_use integer NOT NULL
    );
END;
GO

/*
Cleanup, run before the cases and after them: puts the server back as it was
*/
CREATE PROCEDURE
    #oer_test_cleanup
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @job_name sysname = NULL,
        @saved_advanced integer = NULL,
        @saved_threshold integer = NULL,
        @jobs CURSOR;

    SET @jobs = CURSOR LOCAL FAST_FORWARD FOR
        SELECT
            j.name
        FROM msdb.dbo.sysjobs AS j
        WHERE j.name LIKE N'oer-test-%';

    OPEN @jobs;

    FETCH NEXT
    FROM @jobs
    INTO @job_name;

    WHILE @@FETCH_STATUS = 0
    BEGIN
        EXECUTE msdb.dbo.sp_delete_job
            @job_name = @job_name,
            @delete_history = 1;

        FETCH NEXT
        FROM @jobs
        INTO @job_name;
    END;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_fixed_clock;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_bp_rolled_between;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_clash;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_first;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_roll;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_multi;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_rolled;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_nozone;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_utcgain;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_dstgain;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_gone;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_gone_rolled;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_history;

    DROP TABLE IF EXISTS dbo.oer_test_history_kept;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_blocked_process'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_blocked_process'
    )
    BEGIN
        DROP EVENT SESSION oer_test_blocked_process ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_rolled'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_rolled ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_rolled'
    )
    BEGIN
        DROP EVENT SESSION oer_test_rolled ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_dropped_events'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_dropped_events ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_dropped_events'
    )
    BEGIN
        DROP EVENT SESSION oer_test_dropped_events ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_dropped_buffers'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_dropped_buffers ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_dropped_buffers'
    )
    BEGIN
        DROP EVENT SESSION oer_test_dropped_buffers ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_filtered'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_filtered ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_filtered'
    )
    BEGIN
        DROP EVENT SESSION oer_test_filtered ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_order'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_order ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_order'
    )
    BEGIN
        DROP EVENT SESSION oer_test_order ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_none'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_none ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_none'
    )
    BEGIN
        DROP EVENT SESSION oer_test_none ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_clash'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_clash ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_clash'
    )
    BEGIN
        DROP EVENT SESSION oer_test_clash ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_own'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_own ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_own'
    )
    BEGIN
        DROP EVENT SESSION oer_test_own ON SERVER;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'oer_test_upper'
    )
    BEGIN
        ALTER EVENT SESSION oer_test_upper ON SERVER STATE = STOP;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.server_event_sessions AS s
        WHERE s.name = N'oer_test_upper'
    )
    BEGIN
        DROP EVENT SESSION oer_test_upper ON SERVER;
    END;

    EXECUTE msdb.sys.sp_executesql
        N'IF DATABASE_PRINCIPAL_ID(N''oer_test_reader'') IS NOT NULL DROP USER oer_test_reader;';

    IF DATABASE_PRINCIPAL_ID(N'oer_test_reader') IS NOT NULL
    BEGIN
        DROP USER oer_test_reader;
    END;

    IF SUSER_ID(N'oer_test_reader') IS NOT NULL
    BEGIN
        DROP LOGIN oer_test_reader;
    END;

    SELECT
        @saved_advanced =
        (
            SELECT
                s.value_in_use
            FROM dbo.oer_test_saved_setting AS s
            WHERE s.name = N'show advanced options'
        ),
        @saved_threshold =
        (
            SELECT
                s.value_in_use
            FROM dbo.oer_test_saved_setting AS s
            WHERE s.name = N'blocked process threshold (s)'
        );

    IF @saved_threshold IS NOT NULL
    BEGIN
        EXECUTE sys.sp_configure
            N'show advanced options',
            1;

        RECONFIGURE;

        EXECUTE sys.sp_configure
            N'blocked process threshold (s)',
            @saved_threshold;

        RECONFIGURE;
    END;

    IF @saved_advanced IS NOT NULL
    BEGIN
        EXECUTE sys.sp_configure
            N'show advanced options',
            @saved_advanced;

        RECONFIGURE;
    END;

    DELETE
        s
    FROM dbo.oer_test_saved_setting AS s;
END;
GO

/*
create_time of sys.dm_xe_sessions is a datetime that the server derives anew on
each read, so two reads of one session differ by a few milliseconds. A text with
the start of a session in it is compared exactly except for that time: this puts
the expected time in the place of the time after @marker when the two are within
one second, and leaves the text as it is when they are not.
*/
CREATE PROCEDURE
    #oer_test_fix_start
(
    @text nvarchar(max) OUTPUT,
    @marker nvarchar(100),
    @expected datetime2(3)
)
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @position integer = CHARINDEX(@marker, @text),
        @found datetime2(3) = NULL;

    IF @position > 0
    BEGIN
        SELECT
            @position += LEN(@marker + N'x') - 1, /*LEN does not count the trailing space of the marker*/
            @found = TRY_CONVERT(datetime2(3), SUBSTRING(@text, @position, 23), 126);

        IF @found IS NOT NULL
        AND ABS(DATEDIFF_BIG(MILLISECOND, @found, @expected)) <= 1000
        BEGIN
            SELECT
                @text = STUFF(@text, @position, 29, REPLACE(CONVERT(varchar(23), @expected, 121), ' ', 'T') + N'+00:00');
        END;
    END;
END;
GO

/*
The start of a session by the rule of the reader (#722, #735, #730), read by the
test for the session named. The rule: the later of create_time and the smaller of
c and the time in the name of the file the session writes to now, where c is
create_time plus the gain of the tick count over the clock since the instance
started. create_time is taken as UTC and as local time, by the reader's rule for
a local time (the smaller of the offsets at it and an hour after it, with a time
zone, else the offset of now). The gain is read in UTC on both sides: the
instance start is converted by the same rule for a local time and compared with
SYSUTCDATETIME(). With no time zone name there is no gain, and the start is the
later of create_time and the file time. A time after now is no reading. The
outputs are every value the start is built from, so a failure message can print
them. @start_utc is NULL when the session does not run with an event_file target.
*/
CREATE PROCEDURE
    #oer_test_expected_start
(
    @session sysname,
    @create_utc datetime2(3) OUTPUT,
    @gain_ms bigint OUTPUT,
    @c_utc datetime2(3) OUTPUT,
    @file_utc datetime2(3) OUTPUT,
    @start_utc datetime2(3) OUTPUT
)
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @zone sysname = NULL,
        @sql nvarchar(max) = N'',
        @create_time datetime2(3) = NULL,
        @converted datetime2(3) = NULL,
        @file nvarchar(400) = NULL,
        @name_text nvarchar(400) = NULL,
        @name_ticks bigint = NULL,
        @cand datetime2(3) = NULL,
        @now datetime2(3) = SYSUTCDATETIME();

    SELECT
        @create_utc = NULL,
        @gain_ms = NULL,
        @c_utc = NULL,
        @file_utc = NULL,
        @start_utc = NULL;

    IF CONVERT(integer, SERVERPROPERTY('ProductMajorVersion')) >= 16
    BEGIN
        SET @sql = N'
SELECT
    @zone = CURRENT_TIMEZONE_ID();';

        EXECUTE sys.sp_executesql
            @sql,
            N'@zone sysname OUTPUT',
            @zone OUTPUT;
    END;

    SELECT
        @create_time = s.create_time,
        @file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = @session
    AND   t.target_name = N'event_file';

    IF @create_time IS NULL
    BEGIN
        RETURN;
    END;

    SELECT
        @converted =
            CASE
                WHEN @zone IS NOT NULL
                THEN
                    DATEADD
                    (
                        MINUTE,
                        0 -
                        (
                            SELECT
                                MIN(o.offset_minutes)
                            FROM
                            (
                                VALUES
                                    (DATEPART(TZOFFSET, @create_time AT TIME ZONE @zone)),
                                    (DATEPART(TZOFFSET, DATEADD(HOUR, 1, @create_time) AT TIME ZONE @zone))
                            ) AS o (offset_minutes)
                        ),
                        @create_time
                    )
                ELSE DATEADD(MINUTE, 0 - DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), @create_time)
            END;

    SELECT
        @create_utc =
            CASE
                WHEN @create_time > @converted
                AND  @create_time <= @now
                THEN @create_time
                ELSE @converted
            END;

    IF @zone IS NOT NULL
    BEGIN
        SELECT
            @gain_ms =
                (i.ms_ticks - i.sqlserver_start_time_ms_ticks) -
                DATEDIFF_BIG
                (
                    MILLISECOND,
                    DATEADD
                    (
                        MINUTE,
                        0 -
                        (
                            SELECT
                                MIN(o.offset_minutes)
                            FROM
                            (
                                VALUES
                                    (DATEPART(TZOFFSET, i.sqlserver_start_time AT TIME ZONE @zone)),
                                    (DATEPART(TZOFFSET, DATEADD(HOUR, 1, i.sqlserver_start_time) AT TIME ZONE @zone))
                            ) AS o (offset_minutes)
                        ),
                        i.sqlserver_start_time
                    ),
                    SYSUTCDATETIME()
                )
        FROM sys.dm_os_sys_info AS i;

        IF @gain_ms > 0
        AND @gain_ms < 2000000000
        BEGIN
            SELECT
                @c_utc = DATEADD(MILLISECOND, CONVERT(integer, @gain_ms), @create_utc);
        END;
    END;

    SELECT
        @name_text =
            CASE
                WHEN CHARINDEX(N'_', REVERSE(@file)) > 1
                THEN RIGHT(@file, CHARINDEX(N'_', REVERSE(@file)) - 1)
            END;

    SELECT
        @name_text =
            CASE
                WHEN CHARINDEX(N'.', @name_text) > 0
                THEN LEFT(@name_text, CHARINDEX(N'.', @name_text) - 1)
            END;

    IF LEN(@name_text) BETWEEN 1 AND 18
    AND @name_text NOT LIKE N'%[^0-9]%'
    AND TRY_CONVERT(bigint, @name_text) >= 125911584000000000
    BEGIN
        SELECT
            @name_ticks = CONVERT(bigint, @name_text);

        SELECT
            @file_utc =
                DATEADD
                (
                    MILLISECOND,
                    CONVERT(integer, (@name_ticks % 864000000000) / 10000),
                    DATEADD
                    (
                        DAY,
                        CONVERT(integer, @name_ticks / 864000000000),
                        CONVERT(datetime2(3), N'16010101', 112)
                    )
                );

        IF @file_utc > @now
        BEGIN
            SELECT
                @file_utc = NULL;
        END;
    END;

    /* With no zone name c is NULL, so the candidate is the file time alone */
    SELECT
        @start_utc = @create_utc,
        @cand = @c_utc;

    IF @file_utc IS NOT NULL
    AND (@cand IS NULL OR @file_utc < @cand)
    AND (@c_utc IS NOT NULL OR @zone IS NULL)
    BEGIN
        SELECT
            @cand = @file_utc;
    END;

    IF @cand > @start_utc
    BEGIN
        SELECT
            @start_utc = @cand;
    END;
END;
GO

/*
Writes events to the session named until the file it writes to now is 1 second or more
after c, or until the cap, so that a rule that floors the start at that file can be told
from the rule of the reader (#17). c is create_time plus the gain of the tick count over
the clock, and the gain grows as an instance ages: at a gain of 12.5 s or more the first
file of a session is made before c, so the checks that skip when c is within 250 ms of the
current file all skipped, and plant 75 passed. Each new file made after c is later than the
one before it. It stops at once where c is not read (no time zone name, or a gain of 0 or
less), since no write moves the start then. @batches is the number of batches written, and
the caller reads c and the file time again after the call, so a call that reached the cap
leaves the skip of its own check in place.
*/
CREATE PROCEDURE
    #oer_test_grow_current_file
(
    @session sysname,
    @cap_seconds integer,
    @batches integer OUTPUT
)
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @create_utc datetime2(3) = NULL,
        @gain_ms bigint = NULL,
        @c_utc datetime2(3) = NULL,
        @file_utc datetime2(3) = NULL,
        @start_utc datetime2(3) = NULL,
        @written integer = 0,
        @deadline datetime2(3) = DATEADD(SECOND, @cap_seconds, SYSUTCDATETIME()),
        @msg nvarchar(2000) = REPLICATE(CONVERT(nvarchar(max), N'oer test: this error fills the files of oer_test_order. '), 30);

    SELECT
        @batches = 0;

    WHILE 1 = 1
    BEGIN
        EXECUTE #oer_test_expected_start
            @session = @session,
            @create_utc = @create_utc OUTPUT,
            @gain_ms = @gain_ms OUTPUT,
            @c_utc = @c_utc OUTPUT,
            @file_utc = @file_utc OUTPUT,
            @start_utc = @start_utc OUTPUT;

        IF @c_utc IS NULL
        OR @file_utc IS NULL
        OR @file_utc >= DATEADD(MILLISECOND, 1000, @c_utc)
        OR SYSUTCDATETIME() >= @deadline
        BEGIN
            BREAK;
        END;

        SELECT
            @written = 0;

        WHILE @written < 500
        BEGIN
            BEGIN TRY
                THROW 51998, @msg, 1;
            END TRY
            BEGIN CATCH
                SELECT
                    @written += 1;
            END CATCH;
        END;

        SELECT
            @batches += 1;

        WAITFOR DELAY '00:00:01';
    END;
END;
GO

SET NOCOUNT ON;

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    THROW 51001, N'test.sql runs only in a database named AgentWorkflowsLab.', 1;
END;

EXECUTE #oer_test_cleanup;

DECLARE
    @r nvarchar(max) = NULL,
    @s nvarchar(100) = NULL,
    @sql nvarchar(max) = N'',
    @password nvarchar(100) = NULL,
    @impersonating bit = 0,
    @fail_message nvarchar(4000) = NULL,
    @skipped integer = 0,
    @t_session datetime2(3) = NULL,
    @t_before datetime2(3) = NULL,
    @t_mid datetime2(3) = NULL,
    @clock_waits integer = 0,
    @sh_file nvarchar(400) = NULL,
    @sh_pattern nvarchar(400) = NULL,
    @sh_oldest datetime2(3) = NULL,
    @waited integer = 0,
    @count bigint = NULL,
    @expected nvarchar(40) = NULL,
    @local_start datetime2(3) = NULL,
    @server_zone sysname = NULL,
    @json_rows bigint = NULL,
    @start_utc datetime2(3) = NULL,
    @agent_from nvarchar(200) = NULL,
    @tail nvarchar(4000) = NULL,
    @reason nvarchar(max) = NULL,
    @rolled_oldest datetime2(3) = NULL,
    @rolled_files bigint = NULL,
    @rolled_events bigint = NULL,
    @marker_time datetime2(3) = NULL,
    @c13_create datetime2(3) = NULL,
    @c13_gain bigint = NULL,
    @c13_c datetime2(3) = NULL,
    @c13_file datetime2(3) = NULL,
    @c13_start datetime2(3) = NULL,
    @c13_late integer = NULL,
    @c13_roll nvarchar(max) = NULL,
    @c13_body nvarchar(max) = NULL,
    @c13_covered datetime2(3) = NULL,
    @c13_cov_expected datetime2(3) = NULL,
    @c13_info nvarchar(600) = NULL,
    @after_oldest datetime2(3) = NULL,
    @prior_events bigint = NULL,
    @dropped bigint = NULL,
    @dropped_buffers bigint = NULL,
    @reason_body nvarchar(max) = NULL,
    @drop_tail nvarchar(max) = NULL,
    @drop_cut integer = NULL,
    @drop_pre nvarchar(100) = N' Session oer_test_rolled dropped ',
    @drop_mid1 nvarchar(100) = N' event(s) and ',
    @drop_mid2 nvarchar(100) = N' buffer(s) since it started at ',
    @drop_end nvarchar(400) = N'+00:00. The counters cannot place a drop in the window, so a report in a dropped buffer may be missing.',
    @drop_p1 integer = NULL,
    @drop_p2 integer = NULL,
    @drop_events_text nvarchar(100) = NULL,
    @drop_buffers_text nvarchar(100) = NULL,
    @drop_time_text nvarchar(100) = NULL,
    @drop_form_ok bit = NULL,
    @drop_events_reported bigint = NULL,
    @drop_buffers_reported bigint = NULL,
    @batch_end integer = 0,
    @loop integer = 0,
    @t_mid_local datetime2(3) = NULL,
    @history_oldest_local datetime2(3) = NULL,
    @gap_count bigint = NULL,
    @gap_names nvarchar(max) = NULL,
    @long_job uniqueidentifier = NULL,
    @conv_job uniqueidentifier = NULL,
    @change_utc datetime2(3) = NULL,
    @change_local datetime2(0) = NULL,
    @orphan_job uniqueidentifier = NULL,
    @local_now datetime2(0) = NULL,
    @canceled_job uniqueidentifier = NULL,
    @slack_job uniqueidentifier = NULL,
    @found_before nvarchar(20) = NULL,
    @dr_loop integer = 0,
    @dr_i integer = 0,
    @dr_name sysname = NULL,
    @dr_events bigint = NULL,
    @dr_buffers bigint = NULL,
    @dr_events_after bigint = NULL,
    @dr_buffers_after bigint = NULL,
    @dr_create datetime2(3) = NULL,
    @dr_start datetime2(3) = NULL,
    @dr_name_utc datetime2(3) = NULL,
    @dr_name_ticks bigint = NULL,
    @dr_gain bigint = NULL,
    @dr_cand datetime2(3) = NULL,
    @dr_note nvarchar(max) = NULL,
    @dr_source nvarchar(max) = NULL,
    @dr_expected nvarchar(max) = NULL,
    @dr_found bigint = NULL,
    @dr_threshold integer = NULL,
    @dr_status varchar(20) = NULL,
    @dr_got_reason nvarchar(max) = NULL,
    @dr_got_source nvarchar(max) = NULL,
    @case integer = 0;

CREATE TABLE
    #t_json
(
    result nvarchar(max) NULL
);

BEGIN TRY
    /*
    Every call names the test's own session in @blocked_process_session, so
    the test also runs on a server where another session captures
    blocked_process_report
    */
    INSERT INTO
        dbo.oer_test_saved_setting
    (
        name,
        value_in_use
    )
    SELECT
        name = c.name,
        value_in_use = CONVERT(integer, c.value_in_use)
    FROM sys.configurations AS c
    WHERE c.name IN (N'show advanced options', N'blocked process threshold (s)');

    /*
    Case 1: bad input is precondition, never an empty night
    */
    SELECT
        @case = 1;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = NULL,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'precondition'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'precondition'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'precondition'
    OR ISNULL(JSON_QUERY(@r, '$.input_problems'), N'') <> N'["@since is required."]'
    BEGIN
        THROW 51010, N'case 1: a NULL @since was not precondition.', 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, -1, SYSUTCDATETIME()), 126);

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'precondition'
    OR ISNULL(JSON_QUERY(@r, '$.input_problems'), N'') <> N'["@since has no UTC offset, so it could be local time or UTC: add Z or an offset such as +01:00."]'
    BEGIN
        THROW 51011, N'case 1: a @since with no offset was not precondition.', 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, 1, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'precondition'
    OR ISNULL(JSON_QUERY(@r, '$.input_problems'), N'') <> N'["@since is in the future."]'
    BEGIN
        THROW 51012, N'case 1: a @since in the future was not precondition.', 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(DAY, -40, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'precondition'
    OR ISNULL(JSON_QUERY(@r, '$.input_problems'), N'') <> N'["@since is more than 31 days ago, which is most likely a wrong date."]'
    BEGIN
        THROW 51013, N'case 1: a @since 40 days ago was not precondition.', 1;
    END;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = N'yesterday',
        @server_time_zone = N'Not A Zone',
        @output = 'nothing',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'precondition'
    OR ISNULL(JSON_QUERY(@r, '$.input_problems'), N'') <> N'["@since is not a time: give ISO 8601 with an offset, such as 2026-12-05T00:00:00Z.","@output must be rows, json or none.","@server_time_zone is not a name in sys.time_zone_info."]'
    BEGIN
        THROW 51014, N'case 1: three bad inputs were not all listed as precondition.', 1;
    END;

    RAISERROR(N'PASS case 1: bad input is precondition, and every problem is listed', 0, 1) WITH NOWAIT;

    /*
    Case 2: blocked process reports with the server option at 0 are not_collected,
    even with a running session that covers the window
    */
    SELECT
        @case = 2;

    CREATE EVENT SESSION
        oer_test_blocked_process
    ON SERVER
        ADD EVENT sqlserver.blocked_process_report
        ADD TARGET package0.event_file
        (
            SET filename = N'oer_test_blocked_process.xel',
                max_file_size = 5,
                max_rollover_files = 2
        )
    WITH
        (MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);

    ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = START;

    SELECT
        @t_session = SYSUTCDATETIME();

    EXECUTE sys.sp_configure
        N'show advanced options',
        1;

    RECONFIGURE;

    EXECUTE sys.sp_configure
        N'blocked process threshold (s)',
        0;

    RECONFIGURE;

    /*
    The window starts 1 second after @t_session, and the reader answers
    precondition for a @since that is in the future (#707). A WAITFOR DELAY
    is not a promise about the clock that SYSUTCDATETIME reads. In one CI
    run the reader answered precondition for a @since in the future, and the
    reading that fits the log of that run is that the 2 seconds of this wait
    passed in under 1 second of that clock, so @since was still ahead of the
    reader's now. The log does not show that. The wait goes on until the
    clock itself is 2 seconds past @t_session. 60 turns is only a stop for a
    clock that does not move, and then the case below says what the reader
    answered.
    */
    WHILE SYSUTCDATETIME() < DATEADD(SECOND, 2, @t_session)
    AND   @clock_waits < 60
    BEGIN
        WAITFOR DELAY '00:00:01';

        SELECT
            @clock_waits += 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(SECOND, 1, @t_session), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /*
    A monitoring tool on the instance can set the option back while the test
    runs. The option is read again after the reader: when it is no longer 0
    and threshold_seconds in the output, the value the reader read, is not 0
    either, the reader saw another value, so case 2 is skipped with a line
    that names the instance, and the other cases go on, because case 3 sets
    the option itself. When the reader read 0, case 2 is judged even if the
    option was set back after the read.
    */
    SELECT
        @count = CONVERT(bigint, c.value_in_use)
    FROM sys.configurations AS c
    WHERE c.name = N'blocked process threshold (s)';

    IF ISNULL(@count, -1) <> 0
    AND ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.threshold_seconds'), N'') <> N'0'
    BEGIN
        SELECT
            @skipped += 1;

        SELECT
            @fail_message =
                N'SKIP case 2: the test set blocked process threshold (s) to 0, and it is ' +
                ISNULL(CONVERT(nvarchar(20), @count), N'missing') +
                N' after the reader ran, so something else on this instance, such as a monitoring tool, set it back during the test. Stop every tool that sets this option to run case 2.';

        RAISERROR(@fail_message, 0, 1) WITH NOWAIT;

        SELECT
            @fail_message = NULL;
    END;
    ELSE
    BEGIN
        IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
        OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), '') <> N'the server option blocked process threshold (s) is 0, so the server makes no blocked process reports. Set it, for example to 5 seconds, and run a session that captures sqlserver.blocked_process_report.'
        OR ISNULL(JSON_VALUE(@r, '$.status'), '') IN ('ok', 'empty')
        BEGIN
            /* what the reader answered, so a failure names its cause (#707) */
            SELECT
                @fail_message =
                    LEFT
                    (
                        N'case 2: blocked process reports with the threshold at 0 were not not_collected. overall status ' +
                        ISNULL(JSON_VALUE(@r, '$.status'), N'missing') +
                        N', blocked_process_reports status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                        N', reason ' +
                        ISNULL(CONVERT(nvarchar(1000), JSON_VALUE(@r, '$.parts.blocked_process_reports.reason')), N'missing') +
                        N', overall reasons ' +
                        ISNULL(CONVERT(nvarchar(1000), JSON_QUERY(@r, '$.reasons')), N'missing') +
                        N', since ' +
                        ISNULL(@s, N'missing') +
                        N', now ' +
                        CONVERT(nvarchar(30), CONVERT(datetime2(3), SYSUTCDATETIME()), 126) +
                        N'Z, clock waits ' +
                        CONVERT(nvarchar(11), @clock_waits) +
                        N'.',
                        2000
                    );

            THROW 51020, @fail_message, 1;
        END;

        RAISERROR(N'PASS case 2: threshold 0 makes blocked process reports not_collected', 0, 1) WITH NOWAIT;
    END;

    /*
    Case 3: with the option above 0 and the session running all through the
    window, a window with no blocking is empty
    */
    SELECT
        @case = 3;

    EXECUTE sys.sp_configure
        N'blocked process threshold (s)',
        5;

    RECONFIGURE;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /* The event files of the test session, read the way the reader reads them */
    SELECT
        @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_blocked_process'
    AND   t.target_name = N'event_file';

    SELECT
        @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'empty'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.threshold_seconds'), '') <> '5'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') <> REPLACE(CONVERT(varchar(23), DATEADD(SECOND, 1, @t_session), 121), ' ', 'T') + '+00:00'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), '') <> ISNULL(N'session oer_test_blocked_process, event files ' + @sh_pattern, N'no file')
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), '') <> N'0 report(s) since @since from session oer_test_blocked_process, which runs with blocked process threshold (s) at 5.'
    BEGIN
        THROW 51030, N'case 3: a covered window with no blocking was not empty.', 1;
    END;

    RAISERROR(N'PASS case 3: a covered window with no blocking is empty', 0, 1) WITH NOWAIT;

    /*
    Case 4: a session that started after @since cannot show the window before it
    */
    SELECT
        @case = 4;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @t_session), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') <= REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, -1, @t_session), 121), ' ', 'T') + '+00:00'
    BEGIN
        THROW 51040, N'case 4: a session that started after @since was not not_collected with its start time.', 1;
    END;

    RAISERROR(N'PASS case 4: a session that started after @since is not_collected', 0, 1) WITH NOWAIT;

    /*
    Case 5: with no running session that captures the event, the reports are lost
    */
    SELECT
        @case = 5;

    ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = STOP;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(SECOND, 1, @t_session), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), '') <> N'blocked process threshold (s) is 5, but session oer_test_blocked_process, named in @blocked_process_session, is not running or does not capture sqlserver.blocked_process_report.'
    BEGIN
        THROW 51050, N'case 5: no running session was not not_collected.', 1;
    END;

    ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = START;

    SELECT
        @t_session = SYSUTCDATETIME();

    RAISERROR(N'PASS case 5: no running session makes blocked process reports not_collected', 0, 1) WITH NOWAIT;

    /*
    Case 6: system_health keeps rolling files. A window that starts before its
    oldest event is not_collected, with that oldest time, and never empty.
    */
    SELECT
        @case = 6;

    SELECT
        @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'system_health'
    AND   t.target_name = N'event_file';

    SELECT
        @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

    SELECT
        @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

    IF @sh_oldest IS NULL
    BEGIN
        THROW 51060, N'case 6: system_health on this server has no event file to read.', 1;
    END;

    IF @sh_oldest < DATEADD(DAY, -30, SYSUTCDATETIME())
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 6: system_health on this server reaches back more than 30 days, so no valid @since starts before it', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @sh_oldest), 126) + N'Z';

        EXECUTE dbo.overnight_events_reader
            @blocked_process_session = N'oer_test_blocked_process',
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        /*
        The window is covered from the later of the oldest event and the start of the session (#123). The start
        is the oldest event or earlier on a session that has run since before it, so this is the oldest event
        there. Where the start reads later than the oldest event, covered_from is the start, which the test
        reads by the rule of the reader and accepts within the second that #oer_test_fix_start allows.
        */
        EXECUTE #oer_test_expected_start
            @session = N'system_health',
            @create_utc = @dr_create OUTPUT,
            @gain_ms = @dr_gain OUTPUT,
            @c_utc = @dr_cand OUTPUT,
            @file_utc = @dr_name_utc OUTPUT,
            @start_utc = @dr_start OUTPUT;

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
        OR NOT
        (
            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') + '+00:00'
            OR
            (
                @dr_start > @sh_oldest
                AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
            )
        )
        OR ISNULL(JSON_VALUE(@r, '$.status'), '') IN ('ok', 'empty')
        BEGIN
            THROW 51061, N'case 6: a window that starts before the oldest system_health event was not not_collected with that time.', 1;
        END;

        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(SECOND, -2, SYSUTCDATETIME()), 126) + N'Z';

        EXECUTE dbo.overnight_events_reader
            @blocked_process_session = N'oer_test_blocked_process',
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
        OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> REPLACE(CONVERT(varchar(23), TRY_CONVERT(datetime2(3), LEFT(@s, LEN(@s) - 1)), 121), ' ', 'T') + '+00:00'
        BEGIN
            THROW 51062, N'case 6: a window inside system_health was not ok or empty.', 1;
        END;

        RAISERROR(N'PASS case 6: a window older than system_health is not_collected with its oldest event', 0, 1) WITH NOWAIT;
    END;

    /*
    Case 7: failed jobs. One job fails. In the other, step 1 fails and goes on to
    step 2, and the job reports success. Both must be reported.
    */
    SELECT
        @case = 7;

    /* @t_before is after the session start and before the jobs exist, a second from each */
    WAITFOR DELAY '00:00:01';

    SELECT
        @t_before = SYSUTCDATETIME();

    WAITFOR DELAY '00:00:01';

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-job-fails',
        @description = N'overnight-events-reader test: a job that fails';

    EXECUTE msdb.dbo.sp_add_jobstep
        @job_name = N'oer-test-job-fails',
        @step_id = 1,
        @step_name = N'fails',
        @subsystem = N'TSQL',
        @database_name = N'master',
        @command = N'THROW 50001, N''oer test: this step fails'', 1;',
        @on_fail_action = 2;

    EXECUTE msdb.dbo.sp_add_jobserver
        @job_name = N'oer-test-job-fails';

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-step-fails-job-succeeds',
        @description = N'overnight-events-reader test: step 1 fails and goes on, the job succeeds';

    EXECUTE msdb.dbo.sp_add_jobstep
        @job_name = N'oer-test-step-fails-job-succeeds',
        @step_id = 1,
        @step_name = N'fails and goes on',
        @subsystem = N'TSQL',
        @database_name = N'master',
        @command = N'THROW 50002, N''oer test: this step fails, the job goes on'', 1;',
        @on_fail_action = 3;

    EXECUTE msdb.dbo.sp_add_jobstep
        @job_name = N'oer-test-step-fails-job-succeeds',
        @step_id = 2,
        @step_name = N'succeeds',
        @subsystem = N'TSQL',
        @database_name = N'master',
        @command = N'SELECT 1;',
        @on_success_action = 1;

    EXECUTE msdb.dbo.sp_add_jobserver
        @job_name = N'oer-test-step-fails-job-succeeds';

    WAITFOR DELAY '00:00:02';

    SELECT
        @t_mid = SYSUTCDATETIME();

    WAITFOR DELAY '00:00:02';

    EXECUTE msdb.dbo.sp_start_job
        @job_name = N'oer-test-job-fails';

    EXECUTE msdb.dbo.sp_start_job
        @job_name = N'oer-test-step-fails-job-succeeds';

    /* Wait for the outcome row, step_id 0, of both jobs */
    WHILE @waited < 90
    AND
    (
        SELECT
            COUNT_BIG(*)
        FROM msdb.dbo.sysjobhistory AS h
        JOIN msdb.dbo.sysjobs AS j
          ON j.job_id = h.job_id
        WHERE j.name LIKE N'oer-test-%'
        AND   h.step_id = 0
    ) < 2
    BEGIN
        WAITFOR DELAY '00:00:01';

        SELECT
            @waited += 1;
    END;

    IF @waited >= 90
    BEGIN
        THROW 51070, N'case 7: the test jobs did not finish in 90 seconds. Is SQL Server Agent running?', 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'ok'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.agent_status'), '') <> 'Running'
    BEGIN
        THROW 51071, N'case 7: failed jobs in a covered window were not ok.', 1;
    END;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        step_id integer '$.step_id',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.kind = 'step_failed'
    AND   e.job_name = N'oer-test-step-fails-job-succeeds'
    AND   e.step_id = 1
    AND   e.job_outcome = 'succeeded';

    IF ISNULL(@count, 0) <> 1
    BEGIN
        THROW 51072, N'case 7: the failed step inside a job that succeeded was not reported.', 1;
    END;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.job_name = N'oer-test-job-fails'
    AND
    (
        (e.kind = 'job_failed' AND e.job_outcome = 'failed')
     OR (e.kind = 'step_failed' AND e.job_outcome = 'failed')
    );

    IF ISNULL(@count, 0) <> 2
    BEGIN
        THROW 51073, N'case 7: the failed job and its failed step were not both reported.', 1;
    END;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name'
    ) AS e
    WHERE e.kind = 'job_failed'
    AND   e.job_name = N'oer-test-step-fails-job-succeeds';

    IF ISNULL(@count, -1) <> 0
    BEGIN
        THROW 51074, N'case 7: a job that succeeded was reported as failed.', 1;
    END;

    /* The same window, written with +01:00 and with -05:00, is the same UTC time and the same events */
    SELECT
        @found_before = JSON_VALUE(@r, '$.parts.failed_jobs.events_found'),
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, 1, @t_before), 126) + N'+01:00';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'ok'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '') <> ISNULL(@found_before, N'none')
    OR ISNULL(JSON_VALUE(@r, '$.since'), '') <> REPLACE(CONVERT(varchar(23), @t_before, 121), ' ', 'T') + '+00:00'
    BEGIN
        THROW 51075, N'case 7: a @since written with +01:00 was not read as the same UTC time.', 1;
    END;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, -5, @t_before), 126) + N'-05:00';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'ok'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '') <> ISNULL(@found_before, N'none')
    OR ISNULL(JSON_VALUE(@r, '$.since'), '') <> REPLACE(CONVERT(varchar(23), @t_before, 121), ' ', 'T') + '+00:00'
    BEGIN
        THROW 51076, N'case 7: a @since written with -05:00 was not read as the same UTC time.', 1;
    END;

    /*
    A window that starts after the runs holds none of them. msdb times are whole
    seconds, at most a second off the true end, so 3 seconds after the outcome
    rows were seen, a second ago is after every run.
    */
    WAITFOR DELAY '00:00:03';

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(SECOND, -1, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'empty'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '') <> '0'
    BEGIN
        THROW 51077, N'case 7: a window that starts after the job runs still listed them.', 1;
    END;

    RAISERROR(N'PASS case 7: a failed job and a failed step inside a job that succeeded are both reported', 0, 1) WITH NOWAIT;

    /*
    Case 8: msdb times are server local time. With the server clock read as
    Tokyo (UTC+9, no daylight saving), the job start in UTC is 9 hours before
    the local time that msdb holds. On a server clock at UTC+h, that start is
    9 - h hours before now: 21 hours at UTC-12, and after now east of UTC+9.
    The window starts 30 hours back, so it holds the start on every server
    clock from UTC-12 to UTC+14. A reader that reads the local time as UTC
    lists the job at the local time, which never equals the expected start.
    */
    SELECT
        @case = 8;

    SELECT
        @local_start =
            DATEADD
            (
                SECOND,
                (h.run_time / 10000) * 3600 + (h.run_time / 100 % 100) * 60 + h.run_time % 100,
                CONVERT(datetime2(3), CONVERT(char(8), h.run_date), 112)
            )
    FROM msdb.dbo.sysjobhistory AS h
    JOIN msdb.dbo.sysjobs AS j
      ON j.job_id = h.job_id
    WHERE j.name = N'oer-test-job-fails'
    AND   h.step_id = 0;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, -30, @t_before), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @server_time_zone = N'Tokyo Standard Time',
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @expected = REPLACE(CONVERT(varchar(23), DATEADD(HOUR, -9, @local_start), 121), ' ', 'T') + '+00:00';

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        started varchar(40) '$.started'
    ) AS e
    WHERE e.kind = 'job_failed'
    AND   e.job_name = N'oer-test-job-fails'
    AND   e.started = @expected;

    IF @local_start IS NULL
    OR ISNULL(@count, 0) <> 1
    OR ISNULL(JSON_VALUE(@r, '$.time_conversion.server_time_zone'), '') <> 'Tokyo Standard Time'
    OR ISNULL(JSON_VALUE(@r, '$.time_conversion.method'), '') <> N'msdb run_date and run_time are server local time; converted to UTC with AT TIME ZONE ''Tokyo Standard Time'' from @server_time_zone.'
    BEGIN
        THROW 51080, N'case 8: a msdb local time on a UTC+9 server clock was not moved 9 hours back to UTC.', 1;
    END;

    /* With no zone given, the zone of this server is used */
    SELECT
        @server_zone = JSON_VALUE(@r, '$.time_conversion.server_time_zone');

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF CONVERT(integer, SERVERPROPERTY('ProductMajorVersion')) >= 16
    BEGIN
        SET @sql = N'
SELECT
    @server_zone = CURRENT_TIMEZONE_ID();';

        EXECUTE sys.sp_executesql
            @sql,
            N'@server_zone sysname OUTPUT',
            @server_zone OUTPUT;

        SELECT
            @expected = REPLACE(CONVERT(varchar(23), CONVERT(datetime2(3), SWITCHOFFSET(@local_start AT TIME ZONE @server_zone, '+00:00')), 121), ' ', 'T') + '+00:00';

        SELECT
            @count = COUNT_BIG(*)
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            started varchar(40) '$.started'
        ) AS e
        WHERE e.kind = 'job_failed'
        AND   e.job_name = N'oer-test-job-fails'
        AND   e.started = @expected;

        IF ISNULL(@count, 0) <> 1
        OR ISNULL(JSON_VALUE(@r, '$.time_conversion.server_time_zone'), '') <> @server_zone
        OR ISNULL(JSON_VALUE(@r, '$.time_conversion.method'), '') <> N'msdb run_date and run_time are server local time; converted to UTC with AT TIME ZONE ''' + @server_zone + N''' from CURRENT_TIMEZONE_ID().'
        BEGIN
            THROW 51081, N'case 8: with no zone given, the job time was not converted with the zone of the server.', 1;
        END;
    END;

    RAISERROR(N'PASS case 8: msdb local times are converted to UTC by the zone of the server clock', 0, 1) WITH NOWAIT;

    /*
    Case 9: a job that existed before @since and keeps no history from before it
    may have lost rows inside the window, so the jobs part is not_collected
    */
    SELECT
        @case = 9;

    SELECT
        @s = CONVERT(nvarchar(30), @t_mid, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /*
    The jobs that the reason must name: created before @since, with no history
    row from before it. The test reads them in server local time, with the
    offset of the clock now, which is right for a time minutes ago.
    */
    SELECT
        @t_mid_local = DATEADD(MINUTE, DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), @t_mid);

    CREATE TABLE
        #t_history
    (
        job_id uniqueidentifier NOT NULL,
        start_local datetime2(3) NOT NULL
    );

    INSERT INTO
        #t_history
    (
        job_id,
        start_local
    )
    SELECT
        job_id = h.job_id,
        start_local =
            DATEADD
            (
                SECOND,
                (h.run_time / 10000) * 3600 + (h.run_time / 100 % 100) * 60 + h.run_time % 100,
                CONVERT(datetime2(3), CONVERT(char(8), h.run_date), 112)
            )
    FROM msdb.dbo.sysjobhistory AS h
    WHERE h.run_date > 0;

    SELECT
        @history_oldest_local = MIN(h.start_local)
    FROM #t_history AS h;

    CREATE TABLE
        #t_gap
    (
        job_name sysname NOT NULL
    );

    INSERT INTO
        #t_gap
    (
        job_name
    )
    SELECT
        job_name = j.name
    FROM msdb.dbo.sysjobs AS j
    LEFT JOIN #t_history AS h
      ON h.job_id = j.job_id
    WHERE CONVERT(datetime2(3), j.date_created) < @t_mid_local
    GROUP BY
        j.job_id,
        j.name
    HAVING
        MIN(h.start_local) > @t_mid_local
     OR
        (
            MIN(h.start_local) IS NULL
        AND (@history_oldest_local IS NULL OR @history_oldest_local > @t_mid_local)
        );

    SELECT
        @gap_count = COUNT_BIG(*)
    FROM #t_gap AS g;

    SELECT
        @gap_names =
            STUFF
            (
                (
                    SELECT
                        [text()] = N', ' + g.job_name
                    FROM #t_gap AS g
                    ORDER BY
                        g.job_name
                    FOR
                        XML
                        PATH(''),
                        TYPE
                ).value('.', 'nvarchar(max)'),
                1,
                2,
                N''
            );

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'not_collected'
    OR @gap_names NOT LIKE N'%oer-test-job-fails%'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.reason'), '') <>
        ISNULL
        (
            CONVERT(nvarchar(20), @gap_count) +
            N' job(s) existed before @since but msdb keeps no history for them from before it (' +
            @gap_names +
            N'), the latest from ' +
            JSON_VALUE(@r, '$.parts.failed_jobs.covered_from') +
            N'. msdb may have trimmed rows inside the window by its row caps, or the job first ran after @since. ' +
            JSON_VALUE(@r, '$.parts.failed_jobs.events_found') +
            N' failure(s) found.',
            N'no expected reason'
        )
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.covered_from'), '') <= REPLACE(CONVERT(varchar(23), @t_mid, 121), ' ', 'T') + '+00:00'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '0') = '0'
    BEGIN
        THROW 51090, N'case 9: a job with no history from before @since did not make the jobs part not_collected.', 1;
    END;

    RAISERROR(N'PASS case 9: a job whose history starts after @since makes the jobs part not_collected', 0, 1) WITH NOWAIT;

    /*
    Case 10: permissions. A login with only VIEW SERVER STATE, SELECT on the two
    msdb tables and EXECUTE on the procedure reads every part. Without one of
    them, the part that needs it is unavailable and names it, never empty.
    */
    SELECT
        @case = 10;

    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'Aa1!';

    SET @sql = N'CREATE LOGIN oer_test_reader WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF, DEFAULT_DATABASE = AgentWorkflowsLab;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL,
        @sql = N'';

    EXECUTE master.sys.sp_executesql
        N'GRANT VIEW SERVER STATE TO oer_test_reader;';

    EXECUTE msdb.sys.sp_executesql
        N'CREATE USER oer_test_reader FOR LOGIN oer_test_reader; GRANT SELECT ON dbo.sysjobs TO oer_test_reader; GRANT SELECT ON dbo.sysjobhistory TO oer_test_reader;';

    CREATE USER oer_test_reader FOR LOGIN oer_test_reader;

    GRANT EXECUTE ON dbo.overnight_events_reader TO oer_test_reader;

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE AS LOGIN = N'oer_test_reader';

    SELECT
        @impersonating = 1;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    REVERT;

    SELECT
        @impersonating = 0;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') NOT IN ('ok', 'empty')
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'ok'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '') <> '3'
    BEGIN
        SELECT
            @fail_message = N'case 10: the login with the listed permissions could not read every part: ' + ISNULL(LEFT(@r, 1500), N'no result');

        THROW 51100, @fail_message, 1;
    END;

    EXECUTE master.sys.sp_executesql
        N'REVOKE VIEW SERVER STATE FROM oer_test_reader;';

    EXECUTE AS LOGIN = N'oer_test_reader';

    SELECT
        @impersonating = 1;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    REVERT;

    SELECT
        @impersonating = 0;

    /* One check for each part, so the error number says which part read as a quiet night */
    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'unavailable'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.reason'), '') <> N'VIEW SERVER STATE is needed to read system_health, and this login does not have it.'
    BEGIN
        THROW 51101, N'case 10: with no VIEW SERVER STATE, the deadlock part was not unavailable naming it.', 1;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'unavailable'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), '') <> N'VIEW SERVER STATE is needed to see the Extended Events sessions, and this login does not have it.'
    BEGIN
        THROW 51103, N'case 10: with no VIEW SERVER STATE, the blocked process part was not unavailable naming it.', 1;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'unavailable'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.reason'), '') <> N'this login lacks VIEW SERVER STATE (to see whether SQL Server Agent runs).'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.events_found'), '') <> '0'
    BEGIN
        THROW 51104, N'case 10: with no VIEW SERVER STATE, the jobs part was not unavailable naming it, with no events.', 1;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'unavailable'
    BEGIN
        THROW 51105, N'case 10: with no VIEW SERVER STATE, the overall status was not unavailable.', 1;
    END;

    EXECUTE master.sys.sp_executesql
        N'GRANT VIEW SERVER STATE TO oer_test_reader;';

    EXECUTE msdb.sys.sp_executesql
        N'REVOKE SELECT ON dbo.sysjobhistory FROM oer_test_reader;';

    EXECUTE AS LOGIN = N'oer_test_reader';

    SELECT
        @impersonating = 1;

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    REVERT;

    SELECT
        @impersonating = 0;

    IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'unavailable'
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.reason'), '') <> N'this login lacks SELECT on msdb.dbo.sysjobhistory.'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
    OR ISNULL(JSON_VALUE(@r, '$.status'), '') <> 'unavailable'
    BEGIN
        THROW 51102, N'case 10: with no SELECT on msdb.dbo.sysjobhistory, the jobs part was not unavailable naming it.', 1;
    END;

    RAISERROR(N'PASS case 10: the listed permissions are enough, and a missing one is unavailable and named', 0, 1) WITH NOWAIT;

    /*
    Case 11: @output = 'json' returns the same document as one result set
    */
    SELECT
        @case = 11;

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    INSERT
        #t_json
    (
        result
    )
    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'json',
        @result_json = @r OUTPUT;

    SELECT
        @json_rows = COUNT_BIG(*)
    FROM #t_json AS t
    WHERE ISJSON(t.result) = 1
    AND   JSON_VALUE(t.result, '$.status') = JSON_VALUE(@r, '$.status')
    AND   JSON_VALUE(t.result, '$.parts.failed_jobs.events_found') = JSON_VALUE(@r, '$.parts.failed_jobs.events_found');

    IF ISNULL(@json_rows, 0) <> 1
    OR
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_json AS t
    ) <> 1
    BEGIN
        THROW 51110, N'case 11: @output = json did not return the JSON document as one row.', 1;
    END;

    RAISERROR(N'PASS case 11: @output = json returns the JSON document as one row', 0, 1) WITH NOWAIT;

    /*
    Case 12: SQL Server Agent started inside the window, so the jobs part is
    not_collected from the Agent start. @since is one minute before SQL Server
    started, so the case runs on a server that started in the last 30 days.
    */
    SELECT
        @case = 12;

    SELECT
        @start_utc = DATEADD(MINUTE, 0 - DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), CONVERT(datetime2(3), i.sqlserver_start_time))
    FROM sys.dm_os_sys_info AS i;

    IF @start_utc < DATEADD(DAY, -30, SYSUTCDATETIME())
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 12: SQL Server started more than 30 days ago, so no valid @since is before the Agent start', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        /* The start the reader must give: from sys.dm_server_services, else the first Agent session, not before SQL Server started */
        SELECT
            @expected = REPLACE(CONVERT(varchar(23), CONVERT(datetime2(3), SWITCHOFFSET(s.last_startup_time, '+00:00')), 121), ' ', 'T') + '+00:00',
            @agent_from = N'last_startup_time in sys.dm_server_services'
        FROM sys.dm_server_services AS s
        WHERE s.servicename LIKE N'SQL Server Agent%'
        AND   s.last_startup_time IS NOT NULL;

        IF @expected IS NULL
        OR @agent_from IS NULL
        BEGIN
            SELECT
                @expected =
                    REPLACE
                    (
                        CONVERT
                        (
                            varchar(23),
                            DATEADD
                            (
                                MINUTE,
                                0 - DATEPART(TZOFFSET, SYSDATETIMEOFFSET()),
                                CASE
                                    WHEN MIN(es.login_time) < MAX(i.sqlserver_start_time)
                                    THEN CONVERT(datetime2(3), MAX(i.sqlserver_start_time))
                                    ELSE CONVERT(datetime2(3), MIN(es.login_time))
                                END
                            ),
                            121
                        ),
                        ' ',
                        'T'
                    ) + '+00:00',
                @agent_from = N'the first login of a SQLAgent session in sys.dm_exec_sessions, not before sqlserver_start_time'
            FROM sys.dm_exec_sessions AS es
            CROSS JOIN sys.dm_os_sys_info AS i
            WHERE es.program_name LIKE N'SQLAgent - %';
        END;

        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @start_utc), 126) + N'Z';

        EXECUTE dbo.overnight_events_reader
            @blocked_process_session = N'oer_test_blocked_process',
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @reason = JSON_VALUE(@r, '$.parts.failed_jobs.reason'),
            @tail =
                N' SQL Server Agent started at ' +
                @expected +
                N' (from ' +
                @agent_from +
                N'), after @since, so it was down for part of the window: a job due while it was down did not run and left no row.';

        IF ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.status'), '') <> 'not_collected'
        OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.agent_started'), '') <> ISNULL(@expected, N'no start')
        OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.covered_from'), '') < ISNULL(@expected, N'~')
        OR @tail IS NULL
        OR ISNULL(RIGHT(@reason, LEN(@tail)), N'') <> @tail
        BEGIN
            SELECT
                @fail_message = N'case 12: an Agent start inside the window did not make the jobs part not_collected from that start: ' + ISNULL(LEFT(@reason, 1500), N'no reason');

            THROW 51120, @fail_message, 1;
        END;

        RAISERROR(N'PASS case 12: an Agent start inside the window makes the jobs part not_collected from that start', 0, 1) WITH NOWAIT;
    END;

    /*
    Case 13: the blocked process session's own files rolled inside the window.
    The session keeps 1 MB files and max_rollover_files 2, and an error_reported
    event on one test error number fills them. One marker event first: with one
    file of two, the part is empty. Then the loop writes events until the
    files roll, which the oldest kept event, later than the marker, proves:
    the part is not_collected from that event. A window from just after that
    event is empty again. The file name is new on each run, so files from an
    earlier run are not read. The session captures every blocked_process_report,
    so the reader takes it as covering the window; real blocking on the instance
    while the case runs would add reports to its files.
    Then session oer_test_filtered, which captures the reports only with
    duration 0 and starts before oer_test_rolled: named, it is not_collected with
    its filter in the reason and the source, and with no session named, the
    reader takes an unfiltered session over it.
    */
    SELECT
        @case = 13;

    SET @sql = N'
CREATE EVENT SESSION
    oer_test_filtered
ON SERVER
    ADD EVENT sqlserver.blocked_process_report
    (
        WHERE duration = 0
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_filtered_' + CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())) + N'.xel'',
            max_file_size = 1,
            max_rollover_files = 2
    )
WITH
    (MAX_MEMORY = 512 KB, MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @sql;

    ALTER EVENT SESSION oer_test_filtered ON SERVER STATE = START;

    WAITFOR DELAY '00:00:01';

    SET @sql = N'
CREATE EVENT SESSION
    oer_test_rolled
ON SERVER
    ADD EVENT sqlserver.blocked_process_report,
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51999
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_rolled_' + CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())) + N'.xel'',
            max_file_size = 1,
            max_rollover_files = 2
    )
WITH
    (MAX_MEMORY = 512 KB, MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @sql = N'';

    ALTER EVENT SESSION oer_test_rolled ON SERVER STATE = START;

    WAITFOR DELAY '00:00:01';

    SELECT
        @t_before = SYSUTCDATETIME();

    WAITFOR DELAY '00:00:01';

    SELECT
        @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_rolled'
    AND   t.target_name = N'event_file';

    SELECT
        @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

    /* The marker: one event, in one file of the two the session keeps */
    BEGIN TRY
        THROW 51999, N'oer test: the marker in the files of oer_test_rolled.', 1;
    END TRY
    BEGIN CATCH
        SELECT
            @loop = 0;
    END CATCH;

    WAITFOR DELAY '00:00:03';

    SELECT
        @marker_time = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_rolled',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF @marker_time IS NULL
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'empty'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') <> REPLACE(CONVERT(varchar(23), @t_before, 121), ' ', 'T') + '+00:00'
    BEGIN
        SELECT
            @fail_message =
                N'case 13: a session with one file of its two, which has not rolled, was not empty (marker event ' +
                ISNULL(REPLACE(CONVERT(varchar(23), @marker_time, 121), ' ', 'T') + '+00:00', N'missing') +
                N'; status expected empty, got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                N'; covered_from expected ' +
                REPLACE(CONVERT(varchar(23), @t_before, 121), ' ', 'T') + '+00:00' +
                N', got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), N'missing') +
                N'): ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), 1200), N'no reason');

        THROW 51131, @fail_message, 1;
    END;

    /*
    The loop writes events in batches of 1000 until the marker is gone from
    the files, which proves the roll. A session drops events when its buffers
    are full, and the size of an event differs between builds, so no fixed
    count is sure to roll the files. The loop stops at 20000 events.
    */
    SELECT
        @rolled_oldest = @marker_time;

    WHILE @rolled_oldest <= @marker_time
    AND   @loop < 20000
    BEGIN
        SELECT
            @batch_end = @loop + 1000;

        WHILE @loop < @batch_end
        BEGIN
            BEGIN TRY
                THROW 51999, N'oer test: this error fills the files of oer_test_rolled. 0123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789', 1;
            END TRY
            BEGIN CATCH
                SELECT
                    @loop += 1;
            END CATCH;
        END;

        WAITFOR DELAY '00:00:03';

        SELECT
            @rolled_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
        FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;
    END;

    /*
    The files are read when two reads 2 seconds apart agree, so that no late
    write moves the oldest kept event between this read and the reader's
    */
    SELECT
        @waited = 0,
        @prior_events = -1,
        @rolled_events = 0;

    WHILE @waited < 10
    AND   @rolled_events <> @prior_events
    BEGIN
        SELECT
            @prior_events = @rolled_events,
            @waited += 1;

        WAITFOR DELAY '00:00:02';

        SELECT
            @rolled_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
            @rolled_files = COUNT_BIG(DISTINCT f.file_name),
            @rolled_events = COUNT_BIG(*)
        FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;
    END;

    /*
    The counts are read before the reader, and a count never falls, so a count
    above 0 here means the reader saw one too and adds its drop sentence (#591).
    The loop above has stopped writing, so a session at 0 here stays at 0.
    */
    SELECT
        @dropped = CONVERT(bigint, s.dropped_event_count),
        @dropped_buffers = CONVERT(bigint, s.dropped_buffer_count)
    FROM sys.dm_xe_sessions AS s
    WHERE s.name = N'oer_test_rolled';

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_rolled',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @expected = REPLACE(CONVERT(varchar(23), @rolled_oldest, 121), ' ', 'T') + '+00:00',
        @reason = JSON_VALUE(@r, '$.parts.blocked_process_reports.reason');

    /*
    A session that dropped events gets one more sentence at the end of the
    reason, whose counts depend on the load of the instance (#591). The case
    cuts that sentence off, compares the rest of the reason exactly, and checks
    the sentence on its own: present exactly when the session dropped events
    or buffers, and then exactly one sentence of the reader's form. The event
    and buffer counts must be whole numbers (digits only) and at least the
    counts the case read before the reader, because a count never falls. The
    session start time must have the shape of a time. Nothing else is free: the
    tail is rebuilt from those three values and compared exactly, so a second
    sentence or any other text after the first one fails the case.
    */
    SELECT
        @drop_cut = CHARINDEX(@drop_pre, @reason);

    SELECT
        @reason_body =
            CASE
                WHEN @drop_cut > 0
                THEN LEFT(@reason, @drop_cut - 1)
                ELSE @reason
            END,
        @drop_tail =
            CASE
                WHEN @drop_cut > 0
                THEN SUBSTRING(@reason, @drop_cut, LEN(@reason) - @drop_cut + 1)
            END;

    /*
    The start of the session by the rule of the reader (#730), read here and not
    assumed. After the roll the start is c, create_time plus the tick gain before the
    session started, so on a build whose gain is over the second the case waited
    before it took @since, c is after @since and the reader names it (#722). That is
    the stated rule, not a failure, so the case expects it: not_collected naming that
    start when it is after @since, and the roll sentence alone when it is not. A
    start after @since by 250 ms or less is too close to call from a second reading of
    the clock, so the case checks the roll sentence only and prints a SKIP line.
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_rolled',
        @create_utc = @c13_create OUTPUT,
        @gain_ms = @c13_gain OUTPUT,
        @c_utc = @c13_c OUTPUT,
        @file_utc = @c13_file OUTPUT,
        @start_utc = @c13_start OUTPUT;

    IF @c13_start IS NULL
    BEGIN
        THROW 51136, N'case 13: the session oer_test_rolled does not run with an event_file target, so the test cannot read its start.', 1;
    END;

    SELECT
        @c13_late =
            CASE
                WHEN @c13_start > DATEADD(MILLISECOND, 250, @t_before) THEN 1
                WHEN @c13_start > DATEADD(MILLISECOND, -20, @t_before) THEN 2 /*the band is on both sides (#17): a start a few ms before the window can be after it by the reader's reading*/
                ELSE 0
            END,
        @c13_info =
            N'INFO case 13: gain ' + ISNULL(CONVERT(varchar(20), @c13_gain), N'(none)') +
            N' ms, c ' + ISNULL(CONVERT(varchar(23), @c13_c, 121), N'(none)') +
            N', create_time ' + CONVERT(varchar(23), @c13_create, 121) +
            N', current file time ' + ISNULL(CONVERT(varchar(23), @c13_file, 121), N'(none)') +
            N', start ' + CONVERT(varchar(23), @c13_start, 121) +
            N', @since ' + CONVERT(varchar(23), @t_before, 121);

    RAISERROR(N'%s', 0, 1, @c13_info) WITH NOWAIT;

    IF @c13_late = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 13: the start is after @since by 250 ms or less, so the case checks the roll sentence only', 0, 1) WITH NOWAIT;
    END;

    SELECT
        @c13_roll =
            N'The files of session oer_test_rolled have rolled: its max_rollover_files is 2, ' +
            CONVERT(nvarchar(20), @rolled_files) +
            N' file(s) hold events, and the oldest kept event is from ' +
            ISNULL(@expected, N'no time') +
            N', after @since, so the reports before then are lost. 0 report(s) found.',
        @c13_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), ''), 23)),
        @c13_cov_expected = CASE WHEN @c13_start > @rolled_oldest THEN @c13_start ELSE @rolled_oldest END;

    IF @c13_late = 1
    BEGIN
        /* The start the reader names comes from a second read of create_time, so it is put on the test's own start when within a second of it */
        EXECUTE #oer_test_fix_start
            @text = @reason_body OUTPUT,
            @marker = N' started no later than ',
            @expected = @c13_start;

        SELECT
            @c13_body =
                N'session oer_test_rolled started no later than ' +
                REPLACE(CONVERT(varchar(23), @c13_start, 121), ' ', 'T') +
                N'+00:00, after @since, so it cannot show the window before then (the start reads late after a restart of the session or a roll of its files, see What it cannot catch). ' +
                @c13_roll;
    END;
    ELSE
    BEGIN
        SELECT
            @c13_body = @c13_roll;
    END;

    /* The three values the sentence carries: the event count, the buffer count and the start time of the session */
    SELECT
        @drop_p1 = CHARINDEX(@drop_mid1, @drop_tail),
        @drop_p2 = CHARINDEX(@drop_mid2, @drop_tail);

    SELECT
        @drop_events_text =
            CASE
                WHEN @drop_p1 > DATALENGTH(@drop_pre) / 2
                THEN SUBSTRING(@drop_tail, DATALENGTH(@drop_pre) / 2 + 1, @drop_p1 - DATALENGTH(@drop_pre) / 2 - 1)
            END,
        @drop_buffers_text =
            CASE
                WHEN @drop_p2 > @drop_p1 + DATALENGTH(@drop_mid1) / 2
                THEN SUBSTRING(@drop_tail, @drop_p1 + DATALENGTH(@drop_mid1) / 2, @drop_p2 - @drop_p1 - DATALENGTH(@drop_mid1) / 2)
            END,
        @drop_time_text =
            CASE
                WHEN @drop_p2 > 0
                THEN SUBSTRING(@drop_tail, @drop_p2 + DATALENGTH(@drop_mid2) / 2, 23)
            END;

    /*
    One sentence of the reader's form: both counts are 1 to 18 digits and
    nothing else, the start time has the shape of a time, and the tail equals
    the sentence rebuilt from those three values, so no second sentence and no
    other text can follow it.
    */
    SELECT
        @drop_form_ok =
            CASE
                WHEN @drop_tail IS NULL
                THEN NULL
                WHEN @drop_events_text LIKE N'%[^0-9]%'
                OR   @drop_buffers_text LIKE N'%[^0-9]%'
                OR   ISNULL(LEN(@drop_events_text), 0) NOT BETWEEN 1 AND 18
                OR   ISNULL(LEN(@drop_buffers_text), 0) NOT BETWEEN 1 AND 18
                OR   ISNULL(@drop_time_text, N'') NOT LIKE N'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9]'
                THEN 0
                WHEN @drop_tail =
                    @drop_pre +
                    @drop_events_text +
                    @drop_mid1 +
                    @drop_buffers_text +
                    @drop_mid2 +
                    @drop_time_text +
                    @drop_end
                THEN 1
                ELSE 0
            END;

    SELECT
        @drop_events_reported = CASE WHEN @drop_form_ok = 1 THEN CONVERT(bigint, @drop_events_text) END,
        @drop_buffers_reported = CASE WHEN @drop_form_ok = 1 THEN CONVERT(bigint, @drop_buffers_text) END;

    /* The oldest kept event again, after the reader: a change means the files moved under the read */
    SELECT
        @after_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

    IF @after_oldest <> @rolled_oldest
    BEGIN
        SELECT
            @fail_message =
                N'case 13: the instance, not the reader: the files of oer_test_rolled rolled again while the reader read them (oldest kept event ' +
                ISNULL(@expected, N'missing') +
                N' before the reader, ' +
                REPLACE(CONVERT(varchar(23), @after_oldest, 121), ' ', 'T') + '+00:00' +
                N' after it), so the test has no fixed oldest event to compare.';

        THROW 51133, @fail_message, 1;
    END;

    /* The proof of a roll: the marker is gone, so the oldest kept event is later than it */
    IF @rolled_oldest IS NULL
    OR @rolled_oldest <= @marker_time
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
    OR 1 =
        CASE
            WHEN @c13_late = 0
            THEN CASE WHEN ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') = ISNULL(@expected, N'no time') THEN 0 ELSE 1 END
            WHEN @c13_late = 1
            THEN CASE WHEN ABS(DATEDIFF_BIG(MILLISECOND, @c13_covered, @c13_cov_expected)) <= 1000 THEN 0 ELSE 1 END
            ELSE 0
        END
    OR 1 =
        CASE
            WHEN @c13_late = 2
            THEN CASE WHEN RIGHT(ISNULL(@reason_body, N''), LEN(@c13_roll)) = @c13_roll THEN 0 ELSE 1 END
            ELSE CASE WHEN ISNULL(@reason_body, N'') = @c13_body THEN 0 ELSE 1 END
        END
    /*
    The drop sentence is there exactly when the session dropped events or
    buffers (#591). Then it is exactly one sentence of the reader's form with
    whole-number counts, and each reported count is at least the count the case
    read before the reader, since a count never falls.
    */
    OR 1 =
        CASE
            WHEN ISNULL(@dropped, 0) > 0
            OR   ISNULL(@dropped_buffers, 0) > 0
            THEN
                CASE
                    WHEN @drop_form_ok = 1
                    AND  @drop_events_reported >= ISNULL(@dropped, 0)
                    AND  @drop_buffers_reported >= ISNULL(@dropped_buffers, 0)
                    THEN 0
                    ELSE 1
                END
            WHEN @drop_tail IS NULL
            THEN 0
            ELSE 1
        END
    BEGIN
        SELECT
            @fail_message =
                N'case 13: rolled files of the blocked process session did not make the part not_collected from the oldest kept event (' +
                CONVERT(nvarchar(20), ISNULL(@rolled_files, 0)) +
                N' files, ' +
                CONVERT(nvarchar(20), ISNULL(@rolled_events, 0)) +
                N' of ' +
                CONVERT(nvarchar(20), @loop) +
                N' events kept, ' +
                ISNULL(CONVERT(nvarchar(20), @dropped), N'unknown') +
                N' events and ' +
                ISNULL(CONVERT(nvarchar(20), @dropped_buffers), N'unknown') +
                N' buffers dropped by the session before the reader (the reader reported ' +
                ISNULL(CONVERT(nvarchar(20), @drop_events_reported), N'no valid count') +
                N' events and ' +
                ISNULL(CONVERT(nvarchar(20), @drop_buffers_reported), N'no valid count') +
                N' buffers); marker event ' +
                ISNULL(REPLACE(CONVERT(varchar(23), @marker_time, 121), ' ', 'T') + '+00:00', N'missing') +
                N', and the oldest kept event must be later; status expected not_collected, got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                N'; covered_from expected ' +
                ISNULL(@expected, N'missing') +
                N', got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), N'missing') +
                N'; start by the rule ' + CONVERT(varchar(23), @c13_start, 121) + N' (gain ' + ISNULL(CONVERT(varchar(20), @c13_gain), N'none') + N' ms), @since ' + CONVERT(varchar(23), @t_before, 121) +
                N', ' + CASE @c13_late WHEN 1 THEN N'the start is after @since, so the reason must name it' WHEN 2 THEN N'the start is within 250 ms of @since' ELSE N'the start is before @since, so the reason holds the roll sentence alone' END +
                N'): ' +
                ISNULL(LEFT(@reason, 1200), N'no reason');

        THROW 51130, @fail_message, 1;
    END;

    /* A window from 1 ms after the oldest kept event: the files at their limit hold all of it */
    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MILLISECOND, 1, @rolled_oldest), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_rolled',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /*
    The same rule as above (#730): a start after this window (c, late by the gain
    before the session started) makes it not_collected from that start, not empty.
    A start after the window by 250 ms or less is too close to call: a SKIP line.
    */
    SELECT
        @c13_late =
            CASE
                WHEN @c13_start > DATEADD(MILLISECOND, 251, @rolled_oldest) THEN 1
                WHEN @c13_start > DATEADD(MILLISECOND, -19, @rolled_oldest) THEN 2 /*both sides of the window (#17)*/
                ELSE 0
            END,
        @c13_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), ''), 23));

    IF @c13_late = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 13: the start is after the window that starts just after the oldest kept event by 250 ms or less, so that window is not checked', 0, 1) WITH NOWAIT;
    END;

    IF (@c13_late = 0
        AND
        (
             ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'empty'
          OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') <> REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, 1, @rolled_oldest), 121), ' ', 'T') + '+00:00'
        ))
    OR (@c13_late = 1
        AND
        (
             ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
          OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @c13_covered, @c13_start)), 2000) > 1000
        ))
    /*
    The reason of this window never holds the roll sentence (#17): the oldest kept event is
    not after @since, so nothing rolled away inside the window. A start after the window
    leaves the status and covered_from of the answer above unchanged by a reader that adds the
    roll sentence to every window at the limit (plant 20), so only the reason shows it. It is
    checked in every branch, the SKIP branch included, since neither start reading gives a
    window that starts at the oldest kept event a roll.
    */
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), N'') LIKE N'%The files of session oer_test_rolled have rolled%'
    BEGIN
        SELECT
            @fail_message =
                N'case 13: a window from just after the oldest kept event of files at their limit was not empty (or not_collected from the start when the start is after it, or its reason holds the roll sentence), start ' + CONVERT(varchar(23), @c13_start, 121) + N' (status expected empty, got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                N'; covered_from expected ' +
                ISNULL(REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, 1, @rolled_oldest), 121), ' ', 'T') + '+00:00', N'missing') +
                N', got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), N'missing') +
                N'): ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), 1200), N'no reason');

        THROW 51132, @fail_message, 1;
    END;

    /*
    The session with a filter on the event: not_collected for the whole window,
    so covered_from is missing, with the filter in the reason and the source
    */
    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_filtered',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
    OR JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from') IS NOT NULL
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), '') NOT LIKE N'%oer_test_filtered captures sqlserver.blocked_process_report only where its filter holds%The filter: %duration%'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), '') NOT LIKE N'session oer_test_filtered, event files %, filter on sqlserver.blocked_process_report: %duration%'
    BEGIN
        SELECT
            @fail_message =
                N'case 13: a session that captures the reports only with a filter was not not_collected with the filter named (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                N', covered_from ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), N'missing') +
                N', source ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), 600), N'missing') +
                N'): ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), 1200), N'no reason');

        THROW 51134, @fail_message, 1;
    END;

    /*
    No session named: an unfiltered session wins over the older oer_test_filtered.
    oer_test_blocked_process stops for the call, so that on an instance with no
    other such session, oer_test_filtered is the oldest that captures the event.
    */
    ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = STOP;

    EXECUTE dbo.overnight_events_reader
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    ALTER EVENT SESSION oer_test_blocked_process ON SERVER STATE = START;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), N'missing, filter on') LIKE N'%filter on%'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), N'') LIKE N'%oer_test_filtered%'
    BEGIN
        SELECT
            @fail_message =
                N'case 13: with no session named, the reader took a session with a filter over an unfiltered one (source ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), 600), N'missing') +
                N')';

        THROW 51135, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 13: one file of two is empty, rolled files make the part not_collected from the oldest kept event, a window after that event is empty, a filtered session is not_collected with its filter named, and an unfiltered session wins over it', 0, 1) WITH NOWAIT;

    /*
    Case 14: job history that the test writes itself, so no time waits for
    Agent. Job oer-test-written-long has one run that started 95 minutes ago,
    before @since, and failed after it, with run_duration 13005 (1:30:05), so
    it ended 4 minutes 55 seconds ago, inside the window.
    Job oer-test-written-orphan has a failed step 8 minutes ago, for 4 minutes,
    in a run that left no outcome row, and a later run, 4 minutes ago, that
    started when the step ended and failed at once, so that the end of its
    outcome row is the end of the step and only its start turns it away.
    Job oer-test-written-canceled has one canceled run. The cleanup
    deletes the three jobs with their history.
    The history times are clock arithmetic on SYSDATETIME(), local time. In
    the 95 minutes after an autumn daylight saving change on the instance's
    clock, the long run then started 155 minutes ago by UTC and ended before
    the window, so correct code fails 51140. Run the test outside that hour
    and a half, or on a clock with no daylight saving.
    */
    SELECT
        @case = 14;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-long',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @long_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-orphan',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @orphan_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-canceled',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @canceled_job OUTPUT;

    SELECT
        @local_now = SYSDATETIME();

    /* INSERT with ORDER BY gives the identity values, instance_id, in that order */
    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = v.job_id,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = v.run_status,
        run_date = CONVERT(integer, CONVERT(char(8), v.start_local, 112)),
        run_time = DATEPART(HOUR, v.start_local) * 10000 + DATEPART(MINUTE, v.start_local) * 100 + DATEPART(SECOND, v.start_local),
        run_duration = v.run_duration,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, @long_job, 0, N'(Job outcome)', 0, DATEADD(MINUTE, -95, @local_now), 13005),
            (2, @orphan_job, 1, N'step one', 0, DATEADD(MINUTE, -8, @local_now), 400),
            (3, @orphan_job, 0, N'(Job outcome)', 0, DATEADD(MINUTE, -4, @local_now), 0),
            (4, @canceled_job, 0, N'(Job outcome)', 3, DATEADD(MINUTE, -6, @local_now), 3)
    ) AS v (n, job_id, step_id, step_name, run_status, start_local, run_duration)
    ORDER BY
        v.n;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -9, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /* A job outcome is in the window when the run ended at or after @since, also when it started before */
    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.kind = 'job_failed'
    AND   e.job_name = N'oer-test-written-long'
    AND   e.job_outcome = 'failed';

    IF ISNULL(@count, 0) <> 1
    BEGIN
        THROW 51140, N'case 14: a job that started before @since and failed after it was not reported.', 1;
    END;

    /* run_duration is hhmmss: 13005 is 1 hour, 30 minutes and 5 seconds */
    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        duration_seconds bigint '$.duration_seconds'
    ) AS e
    WHERE e.kind = 'job_failed'
    AND   e.job_name = N'oer-test-written-long'
    AND   e.duration_seconds = 5405;

    IF ISNULL(@count, 0) <> 1
    BEGIN
        THROW 51141, N'case 14: run_duration 13005 was not read as 5405 seconds.', 1;
    END;

    /* The failed step's run left no outcome row, so the next run's outcome, which started after the step, is not its outcome */
    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.kind = 'step_failed'
    AND   e.job_name = N'oer-test-written-orphan';

    IF ISNULL(@count, 0) <> 1
    OR NOT EXISTS
    (
        SELECT
            1/0
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            job_outcome varchar(20) '$.job_outcome'
        ) AS e
        WHERE e.kind = 'step_failed'
        AND   e.job_name = N'oer-test-written-orphan'
        AND   e.job_outcome = 'no_outcome'
    )
    BEGIN
        THROW 51142, N'case 14: a failed step whose run left no outcome row got the outcome of a later run.', 1;
    END;

    /* A canceled run (run_status 3) is listed as job_canceled */
    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.kind = 'job_canceled'
    AND   e.job_name = N'oer-test-written-canceled'
    AND   e.job_outcome = 'canceled';

    IF ISNULL(@count, 0) <> 1
    BEGIN
        THROW 51143, N'case 14: a canceled job was not reported as job_canceled.', 1;
    END;

    RAISERROR(N'PASS case 14: a run that started before @since is listed, run_duration is hhmmss, a step never takes a later run''s outcome, and a canceled job is listed', 0, 1) WITH NOWAIT;

    /*
    Case 15 (#489): the conversion of an msdb local time to UTC, in the hours
    where daylight saving moves the clock, driven through the procedure by fixed
    dates so that it does not depend on the day it runs. Each failed job run is
    written to msdb with the local start time under test and a run_duration long
    enough to end a few minutes ago, so that the run is in the window on any day
    after the dates below. A local time that happens twice, in the hour that
    repeats in autumn, is listed at the later of its two instants and marked
    ambiguous. AT TIME ZONE alone reads the second pass an hour early. A time
    before and after that hour is read once. A time in the hour that spring
    skips has no instant and is read as AT TIME ZONE reads it, not ambiguous.
    Eastern Standard Time is UTC-5, and UTC-4 in daylight saving time.
    A repeated time whose second pass is still to come is listed at its first
    pass and is not ambiguous: the next autumn change of the zone is found from
    the clock, and a run is written at 30 minutes before it, which is in the
    future on any day the test runs. A zone-less call with one fixed offset
    cannot go through the procedure, because it takes its zone from the server.
    */
    SELECT
        @case = 15;

    SELECT
        @fail_message = NULL;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-conversion',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @conv_job OUTPUT;

    CREATE TABLE
        #conversion_cases
    (
        label nvarchar(100) NOT NULL,
        time_zone sysname NOT NULL,
        local_time datetime2(0) NOT NULL,
        want_utc datetime2(3) NOT NULL,
        want_ambiguous bit NOT NULL,
        run_status integer NOT NULL
    );

    INSERT
        #conversion_cases
    (
        label,
        time_zone,
        local_time,
        want_utc,
        want_ambiguous,
        run_status
    )
    SELECT
        t.label,
        t.time_zone,
        CONVERT(datetime2(0), t.local_time),
        CONVERT(datetime2(3), t.want_utc),
        t.want_ambiguous,
        t.run_status
    FROM
    (
        VALUES
            (N'autumn 00:30, before the repeated hour', N'Eastern Standard Time', N'2026-11-01T00:30:00', N'2026-11-01T04:30:00', 0, 0),
            (N'autumn 01:30, first and second pass', N'Eastern Standard Time', N'2026-11-01T01:30:00', N'2026-11-01T06:30:00', 1, 0),
            (N'autumn 01:59:59, last second of the repeated hour', N'Eastern Standard Time', N'2026-11-01T01:59:59', N'2026-11-01T06:59:59', 1, 0),
            (N'autumn 02:00, after the repeated hour', N'Eastern Standard Time', N'2026-11-01T02:00:00', N'2026-11-01T07:00:00', 0, 0),
            (N'spring 01:30, before the skipped hour', N'Eastern Standard Time', N'2026-03-08T01:30:00', N'2026-03-08T06:30:00', 0, 0),
            (N'spring 02:30, in the skipped hour', N'Eastern Standard Time', N'2026-03-08T02:30:00', N'2026-03-08T07:30:00', 0, 0),
            (N'spring 03:30, after the skipped hour', N'Eastern Standard Time', N'2026-03-08T03:30:00', N'2026-03-08T07:30:00', 0, 0),
            (N'half-hour change, 01:15 happens once', N'Lord Howe Standard Time', N'2026-04-05T01:15:00', N'2026-04-04T14:15:00', 0, 0),
            (N'half-hour change, 01:45 happens twice', N'Lord Howe Standard Time', N'2026-04-05T01:45:00', N'2026-04-04T15:15:00', 1, 0)
    ) AS t (label, time_zone, local_time, want_utc, want_ambiguous, run_status);

    /* One job and one server time zone for each call: the zone is a parameter of the reader */
    DECLARE
        @zones CURSOR,
        @zone sysname;

    SET @zones =
        CURSOR
        LOCAL
        FAST_FORWARD
        FOR
        SELECT DISTINCT
            c.time_zone
        FROM #conversion_cases AS c;

    OPEN @zones;

    FETCH NEXT
    FROM @zones
    INTO @zone;

    WHILE @@FETCH_STATUS = 0
    BEGIN
        DELETE
            h
        FROM msdb.dbo.sysjobhistory AS h
        WHERE h.job_id = @conv_job;

        INSERT INTO
            msdb.dbo.sysjobhistory
        (
            job_id,
            step_id,
            step_name,
            sql_message_id,
            sql_severity,
            message,
            run_status,
            run_date,
            run_time,
            run_duration,
            operator_id_emailed,
            operator_id_netsent,
            operator_id_paged,
            retries_attempted,
            server
        )
        SELECT
            job_id = @conv_job,
            step_id = 0,
            step_name = N'(Job outcome)',
            sql_message_id = 0,
            sql_severity = 0,
            message = N'oer test: history written by test.sql',
            run_status = c.run_status,
            run_date = CONVERT(integer, CONVERT(char(8), c.local_time, 112)),
            run_time = DATEPART(HOUR, c.local_time) * 10000 + DATEPART(MINUTE, c.local_time) * 100 + DATEPART(SECOND, c.local_time),
            run_duration = (d.seconds / 3600) * 10000 + (d.seconds % 3600 / 60) * 100 + d.seconds % 60,
            operator_id_emailed = 0,
            operator_id_netsent = 0,
            operator_id_paged = 0,
            retries_attempted = 0,
            server = N'oer-test'
        FROM #conversion_cases AS c
        CROSS APPLY
        (
            /* the run ends five minutes ago, counted from the instant that the case expects, so the zone's offset now (a half-hour zone that is in daylight saving time now) cannot put the end after now */
            SELECT
                seconds =
                    CONVERT
                    (
                        integer,
                        DATEDIFF_BIG
                        (
                            SECOND,
                            c.want_utc,
                            DATEADD(MINUTE, -5, SYSUTCDATETIME())
                        )
                    )
        ) AS d
        WHERE c.time_zone = @zone;

        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(HOUR, -3, SYSUTCDATETIME()), 126) + N'Z';

        EXECUTE dbo.overnight_events_reader
            @blocked_process_session = N'oer_test_blocked_process',
            @server_time_zone = @zone,
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @fail_message =
                ISNULL(@fail_message + N'; ', N'') + c.label + N': got ' +
                ISNULL(CONVERT(nvarchar(30), e.started_utc, 126), N'not listed') + N' ' +
                ISNULL(CONVERT(nvarchar(1), e.time_ambiguous), N'NULL')
        FROM #conversion_cases AS c
        LEFT JOIN
        (
            SELECT
                started_utc = e.started_utc,
                time_ambiguous = e.time_ambiguous,
                local_time = c2.local_time
            FROM OPENJSON(@r, '$.parts.failed_jobs.events')
            WITH
            (
                job_name sysname '$.job_name',
                started_utc datetime2(3) '$.started',
                time_ambiguous bit '$.time_ambiguous'
            ) AS e
            JOIN #conversion_cases AS c2
              ON  c2.time_zone = @zone
              AND c2.want_utc = e.started_utc
            WHERE e.job_name = N'oer-test-written-conversion'
        ) AS e
          ON e.local_time = c.local_time
        WHERE c.time_zone = @zone
        AND   (e.started_utc IS NULL OR e.time_ambiguous <> c.want_ambiguous);

        FETCH NEXT
        FROM @zones
        INTO @zone;
    END;

    /* The next change of Eastern Standard Time back to standard time, an hour boundary in UTC at least an hour from now */
    SELECT
        @change_utc = MIN(DATEADD(HOUR, n.n, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))))
    FROM
    (
        SELECT TOP (9000)
            n = ROW_NUMBER() OVER (ORDER BY (SELECT 1))
        FROM sys.all_objects AS a
        CROSS JOIN sys.all_objects AS b
    ) AS n
    WHERE DATEPART(TZOFFSET, (DATEADD(HOUR, n.n, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time')
        < DATEPART(TZOFFSET, (DATEADD(HOUR, n.n - 1, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time');

    /* 30 minutes before the change, on the clock before it, is a local time that happens twice, both times after now */
    SELECT
        @change_local = CONVERT(datetime2(0), (DATEADD(MINUTE, -30, @change_utc) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time');

    DELETE
        h
    FROM msdb.dbo.sysjobhistory AS h
    WHERE h.job_id = @conv_job;

    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    VALUES
    (
        @conv_job,
        0,
        N'(Job outcome)',
        0,
        0,
        N'oer test: history written by test.sql',
        0,
        CONVERT(integer, CONVERT(char(8), @change_local, 112)),
        DATEPART(HOUR, @change_local) * 10000 + DATEPART(MINUTE, @change_local) * 100 + DATEPART(SECOND, @change_local),
        1,
        0,
        0,
        0,
        0,
        N'oer-test'
    );

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, -3, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Eastern Standard Time',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @fail_message =
            ISNULL(@fail_message + N'; ', N'') + N'second pass still to come, local ' + CONVERT(nvarchar(30), @change_local, 126) +
            N': got ' + ISNULL(CONVERT(nvarchar(30), e.started_utc, 126), N'not listed') + N' ' +
            ISNULL(CONVERT(nvarchar(1), e.time_ambiguous), N'NULL') +
            N', wanted ' + CONVERT(nvarchar(30), DATEADD(MINUTE, -30, @change_utc), 126) + N' 0'
    FROM (SELECT x = 1) AS one
    LEFT JOIN
    (
        SELECT
            started_utc = e.started_utc,
            time_ambiguous = e.time_ambiguous
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            job_name sysname '$.job_name',
            started_utc datetime2(3) '$.started',
            time_ambiguous bit '$.time_ambiguous'
        ) AS e
        WHERE e.job_name = N'oer-test-written-conversion'
    ) AS e
      ON 1 = 1
    WHERE e.started_utc IS NULL
    OR    e.started_utc <> DATEADD(MINUTE, -30, @change_utc)
    OR    e.time_ambiguous <> 0;

    IF @fail_message IS NOT NULL
    BEGIN
        SELECT
            @fail_message = N'case 15: a local time in a daylight saving hour was not read by its offset at that moment: ' + @fail_message;

        THROW 51150, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 15: through the procedure, a local time in the repeated autumn hour is listed at its later instant and ambiguous, and the hours around it, the skipped spring hour and a half-hour change are read as the clock read them, and a second pass still to come is read as its first pass', 0, 1) WITH NOWAIT;

    /*
    Case 16 (#496): the rows output has the same fields as the JSON for each
    event. EXECUTE ... WITH RESULT SETS fails with error 11537 when a result set
    has a different number of columns than the statement names, so a rows output
    without database_names for a deadlock, or without instance_id or time_ambiguous for a job,
    fails here, with or without any event in the window.
    */
    SELECT
        @case = 16;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -9, SYSUTCDATETIME()), 126) + N'Z';

    BEGIN TRY
        EXECUTE dbo.overnight_events_reader
            @blocked_process_session = N'oer_test_blocked_process',
            @since = @s,
            @output = 'rows'
        WITH RESULT SETS
        (
            (part varchar(30), status varchar(20), reason nvarchar(max), since_utc datetimeoffset(3), as_of_utc datetimeoffset(3), covered_from_utc datetimeoffset(3), source nvarchar(max), events_found bigint),
            (event_time_utc datetimeoffset(3), victim_count integer, process_count integer, database_names nvarchar(max), deadlock_graph nvarchar(max)),
            (event_time_utc datetimeoffset(3), blocked_ms bigint, database_name sysname, blocked_spid integer, blocking_spid integer, report nvarchar(max)),
            (kind varchar(20), instance_id integer, job_name sysname, step_id integer, step_name sysname, job_outcome varchar(20), started_utc datetimeoffset(3), ended_utc datetimeoffset(3), duration_seconds bigint, time_ambiguous bit, message nvarchar(4000))
        );
    END TRY
    BEGIN CATCH
        SELECT
            @fail_message = N'case 16: the rows output does not have the fields of the JSON for each event (database_names for a deadlock, instance_id and time_ambiguous for a job): error ' + CONVERT(nvarchar(11), ERROR_NUMBER()) + N': ' + ERROR_MESSAGE();

        THROW 51160, @fail_message, 1;
    END CATCH;

    RAISERROR(N'PASS case 16: the rows output has the fields of the JSON for each event', 0, 1) WITH NOWAIT;

    /*
    Case 17 (#496 item 2): the counts of events and buffers that a session
    dropped are in the reason and the source of its part, and the status does
    not change. The counters cannot place a drop in the window, so they are
    named and not judged.
    Two sessions of the test make the drops, because one session does one
    kind: oer_test_dropped_events loses single events, and
    oer_test_dropped_buffers loses whole buffers. Each has a buffer of the
    smallest size and a flood of error_reported events, written in about a
    second. The expected counts are read from sys.dm_xe_sessions by the test
    itself, so a reader that reports a fixed zero, or leaves out one count,
    fails here. The window starts after the flood, so the session covers it and
    the status is empty (or ok, when real blocking adds a report).
    A session that drops nothing on this instance is skipped.
    The deadlock part reads system_health, which the test cannot make drop
    events, so its counts are what the instance has: when both are 0 the part
    must name no drop, and when either is above 0 it must name both, as the
    blocked process part does. A reader that reports a fixed zero for
    system_health is caught only on an instance where its counters are above 0.
    */
    SELECT
        @case = 17;

    SELECT
        @dr_threshold = CONVERT(integer, c.value_in_use)
    FROM sys.configurations AS c
    WHERE c.name = N'blocked process threshold (s)';

    SELECT
        @dr_loop = 1;

    WHILE @dr_loop <= 2
    BEGIN
        SELECT
            @dr_name =
                CASE
                    WHEN @dr_loop = 1
                    THEN N'oer_test_dropped_events'
                    ELSE N'oer_test_dropped_buffers'
                END;

        SET @sql = N'
CREATE EVENT SESSION
    ' + @dr_name + N'
ON SERVER
    ADD EVENT sqlserver.blocked_process_report,
    ADD EVENT sqlserver.error_reported
    (
        ACTION (sqlserver.sql_text, sqlserver.tsql_stack, sqlserver.client_app_name)
        WHERE error_number = 51998
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''' + @dr_name + N'_' + CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())) + N'.xel'',
            max_file_size = 1,
            max_rollover_files = 2
    )
WITH
    (
        MAX_MEMORY = 600 KB,
        EVENT_RETENTION_MODE = ' +
            CASE
                WHEN @dr_loop = 1
                THEN N'ALLOW_SINGLE_EVENT_LOSS'
                ELSE N'ALLOW_MULTIPLE_EVENT_LOSS'
            END +
            N',
        MAX_DISPATCH_LATENCY = 30 SECONDS,
        MEMORY_PARTITION_MODE = NONE,
        STARTUP_STATE = OFF
    );';

        EXECUTE sys.sp_executesql
            @sql;

        SET @sql = N'ALTER EVENT SESSION ' + @dr_name + N' ON SERVER STATE = START;';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @dr_i = 0;

        WHILE @dr_i < 30000
        BEGIN
            BEGIN TRY
                THROW 51998, N'oer test: this error is written to a session that drops events. 01234567890123456789012345678901234567890123456789', 1;
            END TRY
            BEGIN CATCH
                SELECT
                    @dr_i += 1;
            END CATCH;
        END;

        WAITFOR DELAY '00:00:01';

        SELECT
            @s = CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N'Z';

        SELECT
            @dr_events = s.dropped_event_count,
            @dr_buffers = s.dropped_buffer_count,
            @dr_create = s.create_time,
            @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
        FROM sys.dm_xe_sessions AS s
        JOIN sys.dm_xe_session_targets AS t
          ON t.event_session_address = s.address
        WHERE s.name = @dr_name
        AND   t.target_name = N'event_file';

        IF (@dr_loop = 1 AND ISNULL(@dr_events, 0) = 0)
        OR (@dr_loop = 2 AND ISNULL(@dr_buffers, 0) = 0)
        BEGIN
            SELECT
                @skipped += 1;

            RAISERROR(N'SKIP case 17: session %s dropped none of its kind on this instance, so the reader cannot be checked against a count above 0', 0, 1, @dr_name) WITH NOWAIT;
        END;
        ELSE
        BEGIN
            SELECT
                @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

            /*
            The start of the session by the reader's rule (#735, #730), read by the
            same helper as for case 13 and system_health below: the later of
            create_time and the smaller of create_time plus the tick gain and the time
            in the name of the file the session writes to now. create_time alone is
            not the rule: a gain or a file time more than a second after it is past
            what #oer_test_fix_start accepts (#68).
            */
            EXECUTE #oer_test_expected_start
                @session = @dr_name,
                @create_utc = @dr_create OUTPUT,
                @gain_ms = @dr_gain OUTPUT,
                @c_utc = @dr_cand OUTPUT,
                @file_utc = @dr_name_utc OUTPUT,
                @start_utc = @dr_start OUTPUT;

            EXECUTE dbo.overnight_events_reader
                @blocked_process_session = @dr_name,
                @since = @s,
                @output = 'none',
                @result_json = @r OUTPUT;

            SELECT
                @dr_found = TRY_CONVERT(bigint, JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'));

            SELECT
                @dr_status =
                    CASE
                        WHEN ISNULL(@dr_found, 0) > 0
                        THEN 'ok'
                        ELSE 'empty'
                    END,
                @dr_expected =
                    CONVERT(nvarchar(20), ISNULL(@dr_found, -1)) +
                    N' report(s) since @since from session ' +
                    @dr_name +
                    N', which runs with blocked process threshold (s) at ' +
                    CONVERT(nvarchar(11), @dr_threshold) +
                    N'. Session ' +
                    @dr_name +
                    N' dropped ' +
                    CONVERT(nvarchar(20), @dr_events) +
                    N' event(s) and ' +
                    CONVERT(nvarchar(20), @dr_buffers) +
                    N' buffer(s) since it started at ' +
                    REPLACE(CONVERT(varchar(23), @dr_start, 121), ' ', 'T') +
                    N'+00:00. The counters cannot place a drop in the window, so a report in a dropped buffer may be missing.',
                @dr_source =
                    N'session ' +
                    @dr_name +
                    N', event files ' +
                    @sh_pattern +
                    N', dropped events ' +
                    CONVERT(nvarchar(20), @dr_events) +
                    N', dropped buffers ' +
                    CONVERT(nvarchar(20), @dr_buffers) +
                    N' since the session started at ' +
                    REPLACE(CONVERT(varchar(23), @dr_start, 121), ' ', 'T') +
                    N'+00:00';

            SELECT
                @dr_got_reason = ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), N''),
                @dr_got_source = ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), N'');

            EXECUTE #oer_test_fix_start
                @text = @dr_got_reason OUTPUT,
                @marker = N' since it started at ',
                @expected = @dr_start;

            EXECUTE #oer_test_fix_start
                @text = @dr_got_source OUTPUT,
                @marker = N' since the session started at ',
                @expected = @dr_start;

            IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> @dr_status
            OR @dr_got_reason <> @dr_expected
            OR @dr_got_source <> @dr_source
            BEGIN
                SELECT
                    @fail_message =
                        N'case 17: ' +
                        @dr_name +
                        N' dropped ' +
                        CONVERT(nvarchar(20), @dr_events) +
                        N' event(s) and ' +
                        CONVERT(nvarchar(20), @dr_buffers) +
                        N' buffer(s), and the part was not ' +
                        @dr_status +
                        N' with both counts and the start in its reason and its source (the values of the start first, as a long message may be cut: create_time ' +
                        ISNULL(CONVERT(varchar(23), @dr_create, 121), N'NULL') +
                        N', gain ' +
                        ISNULL(CONVERT(varchar(20), @dr_gain), N'NULL') +
                        N' ms, c ' +
                        ISNULL(CONVERT(varchar(23), @dr_cand, 121), N'NULL') +
                        N', file time ' +
                        ISNULL(CONVERT(varchar(23), @dr_name_utc, 121), N'NULL') +
                        N', start ' +
                        ISNULL(CONVERT(varchar(23), @dr_start, 121), N'NULL') +
                        N'; status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'NULL') +
                        N', reason ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), N'NULL') +
                        N', source ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.source'), N'NULL') +
                        N'; the test expected reason ' +
                        @dr_expected +
                        N', source ' +
                        @dr_source +
                        N')';

                IF @dr_loop = 1
                BEGIN
                    THROW 51170, @fail_message, 1;
                END;

                THROW 51171, @fail_message, 1;
            END;
        END;

        SET @sql = N'ALTER EVENT SESSION ' + @dr_name + N' ON SERVER STATE = STOP; DROP EVENT SESSION ' + @dr_name + N' ON SERVER;';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'',
            @dr_loop += 1;
    END;

    /*
    system_health: the counts are the instance's own. Read them, read the part,
    read them again: a drop between the two reads skips the check.
    */
    SELECT
        @s = CONVERT(nvarchar(30), SYSUTCDATETIME(), 126) + N'Z';

    SELECT
        @dr_events = s.dropped_event_count,
        @dr_buffers = s.dropped_buffer_count,
        @dr_create = s.create_time,
        @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'system_health'
    AND   t.target_name = N'event_file';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @dr_events_after = s.dropped_event_count,
        @dr_buffers_after = s.dropped_buffer_count
    FROM sys.dm_xe_sessions AS s
    WHERE s.name = N'system_health';

    IF @dr_events_after <> @dr_events
    OR @dr_buffers_after <> @dr_buffers
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 17: system_health dropped events while the reader read it, or does not cover the last second, so its counts cannot be checked', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        SELECT
            @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

        /*
        The reader's start is the later of create_time and the smaller of create_time
        plus the gain of the tick count over the clock since the instance started and
        the time in the name of the file the session writes to now (#735), the gain
        read in UTC on both sides, and with no time zone name no gain at all (#730).
        The test reads it with the same rule. The gain is about 0 or negative on
        Windows, so the start there is create_time.
        */
        EXECUTE #oer_test_expected_start
            @session = N'system_health',
            @create_utc = @dr_create OUTPUT,
            @gain_ms = @dr_gain OUTPUT,
            @c_utc = @dr_cand OUTPUT,
            @file_utc = @dr_name_utc OUTPUT,
            @start_utc = @dr_start OUTPUT;

        SELECT
            @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
        FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

        SELECT
            @dr_found = TRY_CONVERT(bigint, JSON_VALUE(@r, '$.parts.deadlocks.events_found'));

        SELECT
            @dr_expected =
                CONVERT(nvarchar(20), ISNULL(@dr_found, -1)) +
                N' deadlock(s) since @since. system_health holds events from ' +
                REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') +
                N'+00:00, so it covers the whole window.' +
                CASE
                    WHEN @dr_events > 0
                    OR   @dr_buffers > 0
                    THEN
                        N' system_health dropped ' +
                        CONVERT(nvarchar(20), @dr_events) +
                        N' event(s) and ' +
                        CONVERT(nvarchar(20), @dr_buffers) +
                        N' buffer(s) since it started at ' +
                        REPLACE(CONVERT(varchar(23), @dr_start, 121), ' ', 'T') +
                        N'+00:00. The counters cannot place a drop in the window, so a deadlock in a dropped buffer may be missing.'
                    ELSE N''
                END,
            @dr_source =
                N'system_health event files ' +
                @sh_pattern +
                CASE
                    WHEN @dr_events > 0
                    OR   @dr_buffers > 0
                    THEN
                        N', dropped events ' +
                        CONVERT(nvarchar(20), @dr_events) +
                        N', dropped buffers ' +
                        CONVERT(nvarchar(20), @dr_buffers) +
                        N' since the session started at ' +
                        REPLACE(CONVERT(varchar(23), @dr_start, 121), ' ', 'T') +
                        N'+00:00'
                    ELSE N''
                END;

        SELECT
            @dr_got_reason = ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.reason'), N''),
            @dr_got_source = ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.source'), N'');

        EXECUTE #oer_test_fix_start
            @text = @dr_got_reason OUTPUT,
            @marker = N' since it started at ',
            @expected = @dr_start;

        EXECUTE #oer_test_fix_start
            @text = @dr_got_source OUTPUT,
            @marker = N' since the session started at ',
            @expected = @dr_start;

        IF @dr_got_reason <> @dr_expected
        OR @dr_got_source <> @dr_source
        BEGIN
            SELECT
                @fail_message =
                    N'case 17: system_health has dropped ' +
                    CONVERT(nvarchar(20), @dr_events) +
                    N' event(s) and ' +
                    CONVERT(nvarchar(20), @dr_buffers) +
                    N' buffer(s), and the deadlock part does not name exactly those (reason ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.reason'), N'NULL') +
                    N', source ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.source'), N'NULL') +
                    N')';

            THROW 51172, @fail_message, 1;
        END;
    END;

    RAISERROR(N'PASS case 17: the dropped event and buffer counts of the session are in the reason and the source, with its start, and the status does not change', 0, 1) WITH NOWAIT;

    /*
    Case 18 (#489, procedure side): a history row that starts in the latest
    repeated hour of Eastern Standard Time and ends inside the window. The
    hour is found by stepping back through UTC hours with AT TIME ZONE, so the
    case needs no SKIP. The row is written with the local time of its first
    pass and a run_duration that ends it ten minutes ago when it is read as its
    second pass. The reader must list it at the second pass, with
    time_ambiguous true, its instance_id, and the count in the reason. Read as
    its first pass it would have ended an hour before the window, and would not
    be listed at all (the #489 failure).
    */
    SELECT
        @case = 18;

    DECLARE
        @back_utc datetime2(3) = NULL,
        @back_start_local datetime2(0) = NULL,
        @back_seconds bigint = NULL,
        @back_instance integer = NULL,
        @back_job uniqueidentifier = NULL,
        @back_ambiguous bigint = NULL,
        @back_want_reason nvarchar(400) = NULL;

    /* The latest change of Eastern Standard Time back to standard time, at least an hour ago */
    SELECT
        @back_utc = MAX(DATEADD(HOUR, 0 - n.n, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))))
    FROM
    (
        SELECT TOP (9000)
            n = ROW_NUMBER() OVER (ORDER BY (SELECT 1))
        FROM sys.all_objects AS a
        CROSS JOIN sys.all_objects AS b
    ) AS n
    WHERE DATEPART(TZOFFSET, (DATEADD(HOUR, 0 - n.n, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time')
        < DATEPART(TZOFFSET, (DATEADD(HOUR, 0 - n.n - 1, CONVERT(datetime2(3), DATEADD(HOUR, DATEDIFF(HOUR, 0, SYSUTCDATETIME()), 0))) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time');

    IF @back_utc IS NULL
    BEGIN
        THROW 51180, N'case 18: no change of Eastern Standard Time back to standard time in the last 9000 hours.', 1;
    END;

    /* 30 minutes before the change, on the clock before it: the first pass of a local time that happens twice */
    SELECT
        @back_start_local = CONVERT(datetime2(0), (DATEADD(MINUTE, -30, @back_utc) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time'),
        @back_seconds =
            DATEDIFF_BIG
            (
                SECOND,
                CONVERT(datetime2(0), (DATEADD(MINUTE, -30, @back_utc) AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time'),
                DATEADD(MINUTE, -10, CONVERT(datetime2(0), (SYSUTCDATETIME() AT TIME ZONE N'UTC') AT TIME ZONE N'Eastern Standard Time'))
            );

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-longrun',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @back_job OUTPUT;

    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    VALUES
    (
        @back_job,
        0,
        N'(Job outcome)',
        0,
        0,
        N'oer test: history written by test.sql',
        0,
        CONVERT(integer, CONVERT(char(8), @back_start_local, 112)),
        DATEPART(HOUR, @back_start_local) * 10000 + DATEPART(MINUTE, @back_start_local) * 100 + DATEPART(SECOND, @back_start_local),
        CONVERT(integer, (@back_seconds / 3600) * 10000 + (@back_seconds % 3600 / 60) * 100 + @back_seconds % 60),
        0,
        0,
        0,
        0,
        N'oer-test'
    );

    SELECT
        @back_instance = MAX(h.instance_id)
    FROM msdb.dbo.sysjobhistory AS h
    WHERE h.job_id = @back_job;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -30, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Eastern Standard Time',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @back_ambiguous = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        time_ambiguous bit '$.time_ambiguous'
    ) AS e
    WHERE e.time_ambiguous = 1;

    SELECT
        @back_want_reason = CONVERT(nvarchar(20), @back_ambiguous) + N' of them have a local time in the hour that repeats when daylight saving ends, which names two instants.';

    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            instance_id integer '$.instance_id',
            started_utc datetime2(3) '$.started',
            time_ambiguous bit '$.time_ambiguous'
        ) AS e
        WHERE e.instance_id = @back_instance
        AND   e.started_utc = DATEADD(MINUTE, 30, @back_utc)
        AND   e.time_ambiguous = 1
    )
    BEGIN
        SELECT
            @fail_message =
                N'case 18: a run that started at local ' + CONVERT(nvarchar(30), @back_start_local, 126) +
                N' in the latest repeated hour and ended ten minutes ago as its second pass was not listed with started ' +
                CONVERT(nvarchar(30), DATEADD(MINUTE, 30, @back_utc), 126) + N', time_ambiguous true and instance_id ' +
                CONVERT(nvarchar(11), @back_instance) + N'. Events: ' + ISNULL(CONVERT(nvarchar(2000), JSON_QUERY(@r, '$.parts.failed_jobs.events')), N'NULL');

        THROW 51180, @fail_message, 1;
    END;

    IF @back_ambiguous < 1
    OR CHARINDEX(@back_want_reason, JSON_VALUE(@r, '$.parts.failed_jobs.reason')) = 0
    BEGIN
        SELECT
            @fail_message =
                N'case 18: the reason of the jobs part does not count the ' + CONVERT(nvarchar(20), @back_ambiguous) +
                N' event(s) with time_ambiguous true: ' + ISNULL(CONVERT(nvarchar(2000), JSON_VALUE(@r, '$.parts.failed_jobs.reason')), N'NULL');

        THROW 51181, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 18: a run that starts in the latest repeated hour and ends inside the window is listed at its second pass, ambiguous, with its instance_id and the count in the reason', 0, 1) WITH NOWAIT;

    /*
    Case 19 (#489, key and end): a clock the test sets. The reader takes its
    now from SYSUTCDATETIME(), so the test makes a copy of the installed
    procedure with that one line pointing at a fixed time, and calls it at
    chosen times. Eastern Standard Time, 2026-11-01: the clock goes from
    02:00 daylight time (06:00Z) back to 01:00. A failure at local 01:30 for
    1 second is 05:30Z in its first pass and 06:30Z in its second. Calls at
    06:05Z and 07:05Z, on either side of 06:30Z, both list the same msdb row,
    at the first and then at the second instant, with the same instance_id
    (the key a caller drops repeats by). A failure at local 01:05 that ran 30
    minutes is 05:05Z or 06:05Z at its start. At 06:10Z the second pass would
    end at 06:35Z, after now, so it can only be the first pass. At 06:40Z it
    can be the second.
    */
    SELECT
        @case = 19;

    DECLARE
        @clock_def nvarchar(max) = OBJECT_DEFINITION(OBJECT_ID(N'dbo.overnight_events_reader')),
        @clock_sql nvarchar(max) = NULL,
        @clock_marker nvarchar(100) = N'@now_utc datetime2(3) = SYSUTCDATETIME()',
        @clock_head integer = NULL,
        @clock_job uniqueidentifier = NULL,
        @clock_now datetime2(3) = NULL,
        @clock_since nvarchar(100) = NULL,
        @clock_fail nvarchar(4000) = NULL,
        @clock_calls CURSOR;

    SELECT
        @clock_head = CHARINDEX(N'dbo.overnight_events_reader', @clock_def);

    IF @clock_head = 0
    OR CHARINDEX(@clock_marker, @clock_def) = 0
    BEGIN
        THROW 51190, N'case 19: the installed procedure has no clock line to point at a fixed time, so the test cannot make its copy.', 1;
    END;

    SELECT
        @clock_def = STUFF(@clock_def, @clock_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_fixed_clock');

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixedclock',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @clock_job OUTPUT;

    CREATE TABLE
        #clock_rows
    (
        label nvarchar(40) NOT NULL,
        local_start datetime2(0) NOT NULL,
        run_duration integer NOT NULL,
        instance_id integer NULL
    );

    INSERT
        #clock_rows
    (
        label,
        local_start,
        run_duration
    )
    VALUES
        (N'1 second at 01:30', '2026-11-01T01:30:00', 1),
        (N'30 minutes at 01:05', '2026-11-01T01:05:00', 3000);

    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = @clock_job,
        step_id = 0,
        step_name = N'(Job outcome)',
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = 0,
        run_date = CONVERT(integer, CONVERT(char(8), r.local_start, 112)),
        run_time = DATEPART(HOUR, r.local_start) * 10000 + DATEPART(MINUTE, r.local_start) * 100 + DATEPART(SECOND, r.local_start),
        run_duration = r.run_duration,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM #clock_rows AS r;

    UPDATE
        r
    SET
        r.instance_id = h.instance_id
    FROM #clock_rows AS r
    JOIN msdb.dbo.sysjobhistory AS h
      ON  h.job_id = @clock_job
      AND h.run_date = CONVERT(integer, CONVERT(char(8), r.local_start, 112))
      AND h.run_time = DATEPART(HOUR, r.local_start) * 10000 + DATEPART(MINUTE, r.local_start) * 100 + DATEPART(SECOND, r.local_start);

    CREATE TABLE
        #clock_calls
    (
        n integer NOT NULL,
        row_label nvarchar(40) NOT NULL,
        now_utc datetime2(3) NOT NULL,
        want_started datetime2(3) NOT NULL,
        want_ambiguous bit NOT NULL
    );

    INSERT
        #clock_calls
    (
        n,
        row_label,
        now_utc,
        want_started,
        want_ambiguous
    )
    VALUES
        (1, N'1 second at 01:30', '2026-11-01T06:05:00', '2026-11-01T05:30:00', 0),
        (2, N'1 second at 01:30', '2026-11-01T07:05:00', '2026-11-01T06:30:00', 1),
        (3, N'30 minutes at 01:05', '2026-11-01T06:10:00', '2026-11-01T05:05:00', 0),
        (4, N'30 minutes at 01:05', '2026-11-01T06:40:00', '2026-11-01T06:05:00', 1);

    SET @clock_calls =
        CURSOR
        LOCAL
        FAST_FORWARD
        FOR
        SELECT
            c.now_utc
        FROM #clock_calls AS c
        ORDER BY
            c.n;

    OPEN @clock_calls;

    FETCH NEXT
    FROM @clock_calls
    INTO @clock_now;

    WHILE @@FETCH_STATUS = 0
    BEGIN
        SELECT
            @clock_sql = REPLACE(@clock_def, @clock_marker, N'@now_utc datetime2(3) = ''' + CONVERT(nvarchar(30), @clock_now, 126) + N'''');

        /* the stored text is a plain CREATE, so each call's copy replaces the one before it */
        DROP PROCEDURE IF EXISTS dbo.oer_test_reader_fixed_clock;

        EXECUTE sys.sp_executesql
            @clock_sql;

        SELECT
            @clock_since = CONVERT(nvarchar(30), DATEADD(HOUR, -1, @clock_now), 126) + N'Z';

        EXECUTE dbo.oer_test_reader_fixed_clock
            @blocked_process_session = N'oer_test_blocked_process',
            @server_time_zone = N'Eastern Standard Time',
            @since = @clock_since,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @clock_fail =
                ISNULL(@clock_fail + N'; ', N'') + c.row_label + N' at now ' + CONVERT(nvarchar(30), c.now_utc, 126) +
                N': got ' + ISNULL(CONVERT(nvarchar(30), e.started_utc, 126), N'not listed') + N' ' +
                ISNULL(CONVERT(nvarchar(1), e.time_ambiguous), N'NULL') + N' key ' + ISNULL(CONVERT(nvarchar(11), e.instance_id), N'NULL') +
                N', wanted ' + CONVERT(nvarchar(30), c.want_started, 126) + N' ' + CONVERT(nvarchar(1), c.want_ambiguous) +
                N' key ' + CONVERT(nvarchar(11), r.instance_id)
        FROM #clock_calls AS c
        JOIN #clock_rows AS r
          ON r.label = c.row_label
        LEFT JOIN
        (
            SELECT
                instance_id = e.instance_id,
                started_utc = e.started_utc,
                time_ambiguous = e.time_ambiguous
            FROM OPENJSON(@r, '$.parts.failed_jobs.events')
            WITH
            (
                instance_id integer '$.instance_id',
                started_utc datetime2(3) '$.started',
                time_ambiguous bit '$.time_ambiguous'
            ) AS e
        ) AS e
          ON e.instance_id = r.instance_id
        WHERE c.now_utc = @clock_now
        AND   (e.started_utc IS NULL OR e.started_utc <> c.want_started OR e.time_ambiguous <> c.want_ambiguous);

        FETCH NEXT
        FROM @clock_calls
        INTO @clock_now;
    END;

    DROP PROCEDURE dbo.oer_test_reader_fixed_clock;

    IF @clock_fail IS NOT NULL
    BEGIN
        SELECT
            @clock_fail = N'case 19: a run in the repeated hour was not listed at the instant that its row and the clock allow, with its own instance_id: ' + @clock_fail;

        THROW 51191, @clock_fail, 1;
    END;

    RAISERROR(N'PASS case 19: with a clock the test sets, the same msdb row is listed at its first instant and then its second with one instance_id, and a run whose second pass would end after now reads as its first pass', 0, 1) WITH NOWAIT;

    /*
    Case 20 (#529): a failed step finds the outcome of its own run by the order
    of the history rows, not by local times. On the first of November 2026
    Eastern Standard Time repeats 01:00 to 01:59. Job oer-test-written-autumn
    has a run that started at 01:50 in the first pass, with step 2 failing at
    01:05 in the second pass, 15 minutes after the clock went back, and the run
    ends as succeeded. The step's local time is before the local start of its
    run, so a match on local times finds no outcome row and says no_outcome.
    Job oer-test-written-autumn-later has a step that fails at 01:20 in a run
    that left no outcome row, and a later run whose outcome starts at 02:30,
    after the repeated hour: that outcome is not its outcome, so the step has
    no_outcome there. Each row's run_duration ends it five minutes ago, counted
    from the instant the row is read as, so that it is in the window on any day
    after the date above. The outcome row of the first job starts at 01:50 in the
    first pass (05:50Z), and a duration counted from 05:50Z ends it five minutes
    ago, so it is read as that instant, not as 06:50Z, which would end it after
    now. The run then ends with its step, as a real run does. Case 21 calls the
    same shape with a clock the test sets, where the row can be read as either
    instant.
    */
    SELECT
        @case = 20;

    DECLARE
        @aut_job uniqueidentifier = NULL,
        @aut_later_job uniqueidentifier = NULL;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-autumn',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @aut_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-autumn-later',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @aut_later_job OUTPUT;

    /* INSERT with ORDER BY gives the identity values, instance_id, in that order */
    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = v.job_id,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = v.run_status,
        run_date = CONVERT(integer, CONVERT(char(8), CONVERT(datetime2(0), v.local_time), 112)),
        run_time = DATEPART(HOUR, CONVERT(datetime2(0), v.local_time)) * 10000 + DATEPART(MINUTE, CONVERT(datetime2(0), v.local_time)) * 100 + DATEPART(SECOND, CONVERT(datetime2(0), v.local_time)),
        run_duration = (d.seconds / 3600) * 10000 + (d.seconds % 3600 / 60) * 100 + d.seconds % 60,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, @aut_job, 1, N'step one', 1, N'2026-11-01T01:50:00', N'2026-11-01T05:50:00', 0),
            (2, @aut_job, 2, N'step two', 0, N'2026-11-01T01:05:00', N'2026-11-01T06:05:00', 1),
            (3, @aut_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:50:00', N'2026-11-01T05:50:00', 1),
            (4, @aut_later_job, 1, N'step one', 0, N'2026-11-01T01:20:00', N'2026-11-01T06:20:00', 1),
            (5, @aut_later_job, 0, N'(Job outcome)', 0, N'2026-11-01T02:30:00', N'2026-11-01T07:30:00', 1)
    ) AS v (n, job_id, step_id, step_name, run_status, local_time, read_as_utc, ends_in_window)
    CROSS APPLY
    (
        SELECT
            seconds =
                CASE
                    WHEN v.ends_in_window = 1
                    THEN CONVERT(integer, DATEDIFF_BIG(SECOND, CONVERT(datetime2(0), v.read_as_utc), DATEADD(MINUTE, -5, SYSUTCDATETIME())))
                    ELSE 1
                END
    ) AS d
    ORDER BY
        v.n;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(HOUR, -3, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Eastern Standard Time',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    /* Every event of the two jobs is pinned: the kind and the outcome of each, and nothing else */
    SELECT
        @fail_message = NULL;

    SELECT
        @fail_message =
            ISNULL(@fail_message + N'; ', N'') + w.job_name + N' ' + w.kind + N': wanted ' + w.job_outcome + N', got ' +
            ISNULL(e.job_outcome, N'not listed')
    FROM
    (
        VALUES
            (N'oer-test-written-autumn', 'step_failed', 'succeeded'),
            (N'oer-test-written-autumn-later', 'step_failed', 'no_outcome'),
            (N'oer-test-written-autumn-later', 'job_failed', 'failed')
    ) AS w (job_name, kind, job_outcome)
    LEFT JOIN
    (
        SELECT
            job_name = e.job_name,
            kind = e.kind,
            job_outcome = e.job_outcome
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            job_outcome varchar(20) '$.job_outcome'
        ) AS e
    ) AS e
      ON  e.job_name = w.job_name
      AND e.kind = w.kind
    WHERE e.job_outcome IS NULL
    OR    e.job_outcome <> w.job_outcome;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        job_name sysname '$.job_name'
    ) AS e
    WHERE e.job_name LIKE N'oer-test-written-autumn%';

    IF @fail_message IS NOT NULL
    OR ISNULL(@count, 0) <> 3
    BEGIN
        SELECT
            @fail_message =
                N'case 20: a failed step was not matched to the outcome of its own run by the order of the history rows (events listed for the two jobs: ' +
                ISNULL(CONVERT(nvarchar(11), @count), N'NULL') + N'): ' + ISNULL(@fail_message, N'none differ');

        THROW 51200, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 20: a step that fails in the second pass of the repeated autumn hour has the outcome of its run, and a step whose run left no outcome row does not take a later run''s', 0, 1) WITH NOWAIT;

    /*
    Case 21 (#529): the outcome row of a failed step, with a clock the test
    sets (the copy of the procedure that case 19 made, called once at 12:00Z on
    2026-11-01, after every row below has ended). Eastern Standard Time repeats
    01:00 to 01:59 that day: 01:xx is xx minutes past 05:00Z in the first pass
    and xx minutes past 06:00Z in the second.
    Job oer-test-written-fixed-own: a run that started at 01:50 in the first
    pass (05:50Z, 20 minutes), a step that fails at 01:05 in the second pass
    (06:05Z, 5 minutes, the last step of the run, so it ends with the run at
    06:10Z), and the run's outcome, succeeded. At 12:00Z the outcome
    row's local start also reads as 06:50Z, and read so it starts after its own
    step. The step has the outcome succeeded only when the row is also tried as
    its earlier instant, 05:50Z.
    Job oer-test-written-fixed-later: a step that fails at 01:20 (05:20Z or
    06:20Z) in a run that left no outcome row, then two later runs. The first,
    at 01:40 for 5 minutes, succeeded: read as 05:40Z it starts before the step
    but ends before the step ends, and read as 06:40Z it starts after the step.
    The second, at 01:10 for 10 minutes, failed, and read as 05:10Z it starts
    before the step and ends after it, so it passes the same test. The step has
    no_outcome: only the first outcome row after the step is tried, and it is
    not the step's. The failed second run is listed as a failed job.
    Job oer-test-written-fixed-runs: two runs at 03:10 and 03:30, after the
    repeated hour, each of 2 minutes with a failed step that lasts the 2 minutes
    and an outcome row. The first run succeeded and the second failed, so each
    step has the outcome of its own run, which the order of the rows by
    instance_id gives and no other order does.
    Job oer-test-written-fixed-outcome-only (#618): a step that fails at 01:20
    in the second pass (06:20Z) for 1 minute in a run that left no outcome row,
    then a later run at 01:40 (05:40Z) for 50 minutes that succeeded, with an
    outcome row and no step rows of its own. The outcome row starts before the
    step, and its run lasts long enough to cover the step, but it ends at 06:30Z
    and the step ends at 06:21Z, 9 minutes later, past the 5 minutes that the
    end test allows, so the step has no_outcome. Only the end of the run turns
    the row away: there is no row between to try.
    Job oer-test-written-fixed-seconds (#618): the margins of the end test, on
    five runs at 03:50, 04:10, 04:30, 04:50 and 05:10, each with a failed step
    that is the last row of its run and an outcome row that succeeded. Agent
    writes the outcome row after the last step row, and a lock on
    msdb.dbo.sysjobhistory held its write 6 seconds in a run made on a test
    instance, so the outcome row may end after the step row and the step has
    the outcome of its own run in runs 1, 2, 3 and 5. Run 1: a step of 58 seconds in a run of 60, the run
    ends 2 seconds after the step (whole seconds). Run 2: a step of 54 seconds
    in a run of 60, the outcome row written 6 seconds late. Run 3: a step of 60
    seconds in a run of 300, the outcome row written 4 minutes late. Run 4: the
    other side, a step of 63 seconds in a run of 60, so the last row ends 3
    seconds after the outcome row's run. A step does not end after its own run,
    so the step has no_outcome. Run 5: the edge of the margin, a step of 60
    seconds in a run of 360, so the outcome row's run ends exactly 300 seconds
    (5 minutes) after the step and the step keeps the outcome.
    */
    SELECT
        @case = 21;

    DECLARE
        @fx_own_job uniqueidentifier = NULL,
        @fx_later_job uniqueidentifier = NULL,
        @fx_runs_job uniqueidentifier = NULL,
        @fx_only_job uniqueidentifier = NULL,
        @fx_secs_job uniqueidentifier = NULL;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixed-own',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @fx_own_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixed-later',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @fx_later_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixed-runs',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @fx_runs_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixed-outcome-only',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @fx_only_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-fixed-seconds',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @fx_secs_job OUTPUT;

    /* INSERT with ORDER BY gives the identity values, instance_id, in that order */
    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = v.job_id,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = v.run_status,
        run_date = CONVERT(integer, CONVERT(char(8), CONVERT(datetime2(0), v.local_time), 112)),
        run_time = DATEPART(HOUR, CONVERT(datetime2(0), v.local_time)) * 10000 + DATEPART(MINUTE, CONVERT(datetime2(0), v.local_time)) * 100 + DATEPART(SECOND, CONVERT(datetime2(0), v.local_time)),
        run_duration = (v.seconds / 3600) * 10000 + (v.seconds % 3600 / 60) * 100 + v.seconds % 60,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, @fx_own_job, 1, N'step one', 1, N'2026-11-01T01:50:00', 600),
            (2, @fx_own_job, 2, N'step two', 0, N'2026-11-01T01:05:00', 300),
            (3, @fx_own_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:50:00', 1200),
            (4, @fx_later_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 1),
            (5, @fx_later_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:40:00', 300),
            (6, @fx_later_job, 0, N'(Job outcome)', 0, N'2026-11-01T01:10:00', 600),
            (7, @fx_runs_job, 1, N'step one run 1', 0, N'2026-11-01T03:10:00', 120),
            (8, @fx_runs_job, 0, N'(Job outcome)', 1, N'2026-11-01T03:10:00', 120),
            (9, @fx_runs_job, 1, N'step one run 2', 0, N'2026-11-01T03:30:00', 120),
            (10, @fx_runs_job, 0, N'(Job outcome)', 0, N'2026-11-01T03:30:00', 120),
            (11, @fx_only_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 60),
            (12, @fx_only_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:40:00', 3000),
            (13, @fx_secs_job, 1, N'step one run 1', 0, N'2026-11-01T03:50:00', 58),
            (14, @fx_secs_job, 0, N'(Job outcome)', 1, N'2026-11-01T03:50:00', 60),
            (15, @fx_secs_job, 1, N'step one run 2', 0, N'2026-11-01T04:10:00', 54),
            (16, @fx_secs_job, 0, N'(Job outcome)', 1, N'2026-11-01T04:10:00', 60),
            (17, @fx_secs_job, 1, N'step one run 3', 0, N'2026-11-01T04:30:00', 60),
            (18, @fx_secs_job, 0, N'(Job outcome)', 1, N'2026-11-01T04:30:00', 300),
            (19, @fx_secs_job, 1, N'step one run 4', 0, N'2026-11-01T04:50:00', 63),
            (20, @fx_secs_job, 0, N'(Job outcome)', 1, N'2026-11-01T04:50:00', 60),
            (21, @fx_secs_job, 1, N'step one run 5', 0, N'2026-11-01T05:10:00', 60),
            (22, @fx_secs_job, 0, N'(Job outcome)', 1, N'2026-11-01T05:10:00', 360)
    ) AS v (n, job_id, step_id, step_name, run_status, local_time, seconds)
    ORDER BY
        v.n;

    SELECT
        @clock_now = '2026-11-01T12:00:00',
        @clock_since = N'2026-11-01T04:00:00Z';

    SELECT
        @clock_sql = REPLACE(@clock_def, @clock_marker, N'@now_utc datetime2(3) = ''' + CONVERT(nvarchar(30), @clock_now, 126) + N'''');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_fixed_clock;

    EXECUTE sys.sp_executesql
        @clock_sql;

    EXECUTE dbo.oer_test_reader_fixed_clock
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Eastern Standard Time',
        @since = @clock_since,
        @output = 'none',
        @result_json = @r OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_fixed_clock;

    /* Every event of the three jobs is pinned: the kind, the step and the outcome of each, and nothing else */
    SELECT
        @fail_message = NULL;

    SELECT
        @fail_message =
            ISNULL(@fail_message + N'; ', N'') + w.job_name + N' ' + w.kind + N' ' + w.step_name + N': wanted ' + w.job_outcome + N', got ' +
            ISNULL(e.job_outcome, N'not listed')
    FROM
    (
        VALUES
            (N'oer-test-written-fixed-own', 'step_failed', N'step two', 'succeeded'),
            (N'oer-test-written-fixed-later', 'step_failed', N'step one', 'no_outcome'),
            (N'oer-test-written-fixed-later', 'job_failed', N'(Job outcome)', 'failed'),
            (N'oer-test-written-fixed-runs', 'step_failed', N'step one run 1', 'succeeded'),
            (N'oer-test-written-fixed-runs', 'step_failed', N'step one run 2', 'failed'),
            (N'oer-test-written-fixed-runs', 'job_failed', N'(Job outcome)', 'failed'),
            (N'oer-test-written-fixed-outcome-only', 'step_failed', N'step one', 'no_outcome'),
            (N'oer-test-written-fixed-seconds', 'step_failed', N'step one run 1', 'succeeded'),
            (N'oer-test-written-fixed-seconds', 'step_failed', N'step one run 2', 'succeeded'),
            (N'oer-test-written-fixed-seconds', 'step_failed', N'step one run 3', 'succeeded'),
            (N'oer-test-written-fixed-seconds', 'step_failed', N'step one run 4', 'no_outcome'),
            (N'oer-test-written-fixed-seconds', 'step_failed', N'step one run 5', 'succeeded')
    ) AS w (job_name, kind, step_name, job_outcome)
    LEFT JOIN
    (
        SELECT
            job_name = e.job_name,
            kind = e.kind,
            step_name = e.step_name,
            job_outcome = e.job_outcome
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            step_name sysname '$.step_name',
            job_outcome varchar(20) '$.job_outcome'
        ) AS e
    ) AS e
      ON  e.job_name = w.job_name
      AND e.kind = w.kind
      AND e.step_name = w.step_name
    WHERE e.job_outcome IS NULL
    OR    e.job_outcome <> w.job_outcome;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        job_name sysname '$.job_name'
    ) AS e
    WHERE e.job_name LIKE N'oer-test-written-fixed-%';

    IF @fail_message IS NOT NULL
    OR ISNULL(@count, 0) <> 12
    BEGIN
        SELECT
            @fail_message =
                N'case 21: a failed step was not matched to the outcome of its own run, with the clock at 12:00Z (events listed for the five jobs: ' +
                ISNULL(CONVERT(nvarchar(11), @count), N'NULL') + N'): ' + ISNULL(@fail_message, N'none differ');

        THROW 51210, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 21: with a clock the test sets, a step has the outcome of its own run when the outcome row reads as either instant, takes none from a later run that ends before it, that ends more than 5 minutes after it (#618) or from the run after the first one, each step of two runs has the outcome of its own, and a step whose outcome row is written 6 seconds or 4 minutes late keeps it, as does one whose run ends exactly 5 minutes after it, while one that ends 3 seconds after its run does not', 0, 1) WITH NOWAIT;

    /*
    Case 22 (#496): a roll of the files between the oldest event read and the
    events read of the deadlock part is found, and coverage is judged on a
    second read of the oldest event. The session cannot be made to roll in the
    middle of a call, so the test makes a copy of the installed procedure, as
    case 19 does, with two changes: the file name the part noted before its
    first read is a name that is not the current file, so the part sees a
    roll, and the second read of the oldest event returns a time 7 minutes
    later than it is, as it does when the oldest file was deleted in between.
    A window that starts 1 minute before the oldest system_health event is
    then not_collected from the later time, where the installed procedure
    says it from the real oldest time (case 6).
    */
    SELECT
        @case = 22;

    DECLARE
        @xr_def nvarchar(max) = OBJECT_DEFINITION(OBJECT_ID(N'dbo.overnight_events_reader')),
        @xr_head integer = NULL,
        @xr_name_marker nvarchar(100) = N'@sh_file_before = @sh_file;',
        @xr_time_marker nvarchar(100) = N'@sh_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))',
        @xr_first_marker nvarchar(100) = N'@sh_oldest = CONVERT(datetime2(3), MIN(a.timestamp_utc))',
        @xr_sql nvarchar(max) = NULL,
        @xr_oldest datetime2(3) = NULL,
        @xr_file nvarchar(400) = NULL,
        @xr_pattern nvarchar(400) = NULL;

    SELECT
        @xr_head = CHARINDEX(N'dbo.overnight_events_reader', @xr_def);

    IF @xr_head = 0
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xr_name_marker, N''))) / LEN(@xr_name_marker) <> 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xr_time_marker, N''))) / LEN(@xr_time_marker) <> 3
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xr_first_marker, N''))) / LEN(@xr_first_marker) <> 1
    BEGIN
        THROW 51223, N'case 22: the installed procedure has no single place that notes the file name before the oldest read, no single second read of the oldest event for the deadlock part, and not exactly one whole-file fallback after the filtered first read of the oldest event (#716), so the test cannot make its copy.', 1;
    END;

    SELECT
        @xr_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_rolled_between');

    SELECT
        @xr_sql = REPLACE(@xr_sql, @xr_name_marker, N'@sh_file_before = N''not the current file'';');

    SELECT
        @xr_sql = REPLACE(@xr_sql, @xr_time_marker, N'@sh_oldest_again = DATEADD(MINUTE, 7, CONVERT(datetime2(3), MIN(f.timestamp_utc)))');

    SELECT
        @xr_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'system_health'
    AND   t.target_name = N'event_file';

    SELECT
        @xr_pattern = LEFT(@xr_file, LEN(@xr_file) - CHARINDEX(N'_', REVERSE(@xr_file))) + N'_*.xel';

    SELECT
        @xr_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@xr_pattern, NULL, NULL, NULL) AS f;

    IF @xr_oldest IS NULL
    BEGIN
        THROW 51224, N'case 22: system_health on this server has no event file to read.', 1;
    END;

    IF @xr_oldest < DATEADD(DAY, -30, SYSUTCDATETIME())
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 22: system_health on this server reaches back more than 30 days, so no valid @since starts before it', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        DROP PROCEDURE IF EXISTS dbo.oer_test_reader_rolled_between;

        EXECUTE sys.sp_executesql
            @xr_sql;

        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @xr_oldest), 126) + N'Z';

        EXECUTE dbo.oer_test_reader_rolled_between
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        DROP PROCEDURE dbo.oer_test_reader_rolled_between;

        /*
        The shifted oldest time is 7 minutes after the real one. When system_health restarted more than 7 minutes
        after its oldest kept event, the start is later than that, and the reader answers the start, which is right
        (#123). So the test accepts the shifted time exactly, or the start read by the rule of the reader within the
        second of case 6 when that start is later.
        */
        EXECUTE #oer_test_expected_start
            @session = N'system_health',
            @create_utc = @dr_create OUTPUT,
            @gain_ms = @dr_gain OUTPUT,
            @c_utc = @dr_cand OUTPUT,
            @file_utc = @dr_name_utc OUTPUT,
            @start_utc = @dr_start OUTPUT;

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
        OR NOT
        (
            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, 7, @xr_oldest), 121), ' ', 'T') + '+00:00'
            OR
            (
                @dr_start > DATEADD(MINUTE, 7, @xr_oldest)
                AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
            )
        )
        BEGIN
            SELECT
                @fail_message =
                    N'case 22: with a roll of the files between the reads, the deadlock part was not not_collected from the later oldest time (status ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                    N', covered_from expected ' +
                    REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, 7, @xr_oldest), 121), ' ', 'T') + '+00:00' +
                    N', got ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

            THROW 51220, @fail_message, 1;
        END;

        RAISERROR(N'PASS case 22: a roll of the files between the oldest event read and the events read makes the deadlock part judge coverage on a second read of the oldest event', 0, 1) WITH NOWAIT;
    END;

    /*
    Case 23 (#496): the same for the blocked process part. A roll of the files
    between its oldest event read and its events read is found, and coverage
    is judged on a second read of the oldest event and of the file count. The
    session cannot be made to roll in the middle of a call, so the test makes
    a copy of the installed procedure, as case 22 does, with three changes:
    the file name the part noted before its first read is a name that is not
    the current file, so the part sees a roll, the second read of the oldest
    event returns a time 7 minutes later than it is, and the second read of
    the file count returns one more than it is. The part says not_collected
    from its oldest event only when the files of its session are at
    max_rollover_files, so the test reads the session of case 13 (oer_test_rolled),
    whose files rolled and are at the limit of 2. A window that starts after
    that session started and before its oldest kept event is then
    not_collected from the later time, with the later file count in the
    reason, where the installed procedure says the real oldest time and the
    real count (case 13).
    */
    SELECT
        @case = 23;

    DECLARE
        @xb_def nvarchar(max) = OBJECT_DEFINITION(OBJECT_ID(N'dbo.overnight_events_reader')),
        @xb_head integer = NULL,
        @xb_name_marker nvarchar(100) = N'@bp_file_before = @bp_file;',
        @xb_time_marker nvarchar(100) = N'@bp_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))',
        @xb_count_marker nvarchar(100) = N'@bp_files_again = COUNT_BIG(DISTINCT f.file_name)',
        @xb_sql nvarchar(max) = NULL,
        @xb_file nvarchar(400) = NULL,
        @xb_pattern nvarchar(400) = NULL,
        @xb_oldest datetime2(3) = NULL,
        @xb_files bigint = NULL,
        @xb_expected nvarchar(40) = NULL,
        @xb_reason nvarchar(max) = NULL,
        @xb_cut integer = NULL,
        @xb_body nvarchar(max) = NULL,
        @xb_create datetime2(3) = NULL,
        @xb_gain bigint = NULL,
        @xb_c datetime2(3) = NULL,
        @xb_file_utc datetime2(3) = NULL,
        @xb_start datetime2(3) = NULL,
        @xb_late integer = NULL,
        @xb_roll nvarchar(max) = NULL,
        @xb_want nvarchar(max) = NULL;

    SELECT
        @xb_head = CHARINDEX(N'dbo.overnight_events_reader', @xb_def);

    IF @xb_head = 0
    OR (LEN(@xb_def) - LEN(REPLACE(@xb_def, @xb_name_marker, N''))) / LEN(@xb_name_marker) <> 1
    OR (LEN(@xb_def) - LEN(REPLACE(@xb_def, @xb_time_marker, N''))) / LEN(@xb_time_marker) <> 1
    OR (LEN(@xb_def) - LEN(REPLACE(@xb_def, @xb_count_marker, N''))) / LEN(@xb_count_marker) <> 1
    BEGIN
        THROW 51226, N'case 23: the installed procedure has no single place that notes the file name before the oldest read, no single second read of the oldest event and no single second read of the file count for the blocked process part, so the test cannot make its copy.', 1;
    END;

    SELECT
        @xb_sql = STUFF(@xb_def, @xb_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_bp_rolled_between');

    SELECT
        @xb_sql = REPLACE(@xb_sql, @xb_name_marker, N'@bp_file_before = N''not the current file'';');

    SELECT
        @xb_sql = REPLACE(@xb_sql, @xb_time_marker, N'@bp_oldest_again = DATEADD(MINUTE, 7, CONVERT(datetime2(3), MIN(f.timestamp_utc)))');

    SELECT
        @xb_sql = REPLACE(@xb_sql, @xb_count_marker, N'@bp_files_again = COUNT_BIG(DISTINCT f.file_name) + 1');

    SELECT
        @xb_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_rolled'
    AND   t.target_name = N'event_file';

    IF @xb_file IS NULL
    BEGIN
        THROW 51227, N'case 23: the session oer_test_rolled of case 13 is not running, so there are no rolled files to read.', 1;
    END;

    SELECT
        @xb_pattern = LEFT(@xb_file, LEN(@xb_file) - CHARINDEX(N'_', REVERSE(@xb_file))) + N'_*.xel';

    SELECT
        @xb_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
        @xb_files = COUNT_BIG(DISTINCT f.file_name)
    FROM sys.fn_xe_file_target_read_file(@xb_pattern, NULL, NULL, NULL) AS f;

    IF @xb_oldest IS NULL
    OR @xb_oldest <= @t_before
    OR @xb_files < 2
    BEGIN
        THROW 51227, N'case 23: the files of oer_test_rolled are not at their limit of 2 files with the oldest kept event after the session started, so the test has no rolled files to read the second time of.', 1;
    END;

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_bp_rolled_between;

    EXECUTE sys.sp_executesql
        @xb_sql;

    SELECT
        @s = CONVERT(nvarchar(30), @t_before, 126) + N'Z',
        @xb_expected = REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, 7, @xb_oldest), 121), ' ', 'T') + '+00:00';

    EXECUTE dbo.oer_test_reader_bp_rolled_between
        @blocked_process_session = N'oer_test_rolled',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_bp_rolled_between;

    /* A session that dropped events gets one more sentence at the end of the reason (#591), cut off here as in case 13 */
    SELECT
        @xb_reason = JSON_VALUE(@r, '$.parts.blocked_process_reports.reason');

    SELECT
        @xb_cut = CHARINDEX(N' Session oer_test_rolled dropped ', @xb_reason);

    SELECT
        @xb_body =
            CASE
                WHEN @xb_cut > 0
                THEN LEFT(@xb_reason, @xb_cut - 1)
                ELSE @xb_reason
            END;

    /*
    The start of oer_test_rolled by the rule of the reader (#730), read here as case 13
    does. When it is after @since the reader names it before the roll sentence, which
    is the stated rule and not a failure (#722): on a build whose gain is over the
    second, the start reads after the @since this case took before the session had
    run long. More than 250 ms after @since the case expects that sentence and then
    the roll sentence. Up to 250 ms is too close to call from a second reading of the
    clock, so the case checks the roll sentence at the end and prints a SKIP line.
    Before @since the roll sentence stands alone.
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_rolled',
        @create_utc = @xb_create OUTPUT,
        @gain_ms = @xb_gain OUTPUT,
        @c_utc = @xb_c OUTPUT,
        @file_utc = @xb_file_utc OUTPUT,
        @start_utc = @xb_start OUTPUT;

    IF @xb_start IS NULL
    BEGIN
        THROW 51227, N'case 23: the session oer_test_rolled does not run with an event_file target, so the test cannot read its start.', 1;
    END;

    SELECT
        @xb_late =
            CASE
                WHEN @xb_start > DATEADD(MILLISECOND, 250, @t_before) THEN 1
                WHEN @xb_start > @t_before THEN 2
                ELSE 0
            END;

    SELECT
        @xb_want =
            N'INFO case 23: gain ' + ISNULL(CONVERT(varchar(20), @xb_gain), N'(none)') +
            N' ms, start ' + CONVERT(varchar(23), @xb_start, 121) +
            N', @since ' + CONVERT(varchar(23), @t_before, 121);

    RAISERROR(N'%s', 0, 1, @xb_want) WITH NOWAIT;

    IF @xb_late = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 23: the start is after @since by 250 ms or less, so the case checks the roll sentence only', 0, 1) WITH NOWAIT;
    END;

    SELECT
        @xb_roll =
            N'The files of session oer_test_rolled have rolled: its max_rollover_files is 2, ' +
            CONVERT(nvarchar(20), @xb_files + 1) +
            N' file(s) hold events, and the oldest kept event is from ' +
            @xb_expected +
            N', after @since, so the reports before then are lost. 0 report(s) found.';

    IF @xb_late = 1
    BEGIN
        /* The start the reader names comes from a second read of create_time, so it is put on the test's own start when within a second of it */
        EXECUTE #oer_test_fix_start
            @text = @xb_body OUTPUT,
            @marker = N' started no later than ',
            @expected = @xb_start;

        SELECT
            @xb_want =
                N'session oer_test_rolled started no later than ' +
                REPLACE(CONVERT(varchar(23), @xb_start, 121), ' ', 'T') +
                N'+00:00, after @since, so it cannot show the window before then (the start reads late after a restart of the session or a roll of its files, see What it cannot catch). ' +
                @xb_roll;
    END;
    ELSE
    BEGIN
        SELECT
            @xb_want = @xb_roll;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), '') <> @xb_expected
    OR 1 =
        CASE
            WHEN @xb_late = 2
            THEN CASE WHEN RIGHT(ISNULL(@xb_body, N''), LEN(@xb_roll)) = @xb_roll THEN 0 ELSE 1 END
            ELSE CASE WHEN ISNULL(@xb_body, N'') = @xb_want THEN 0 ELSE 1 END
        END
    BEGIN
        SELECT
            @fail_message =
                N'case 23: with a roll of the files between the reads, the blocked process part was not not_collected from the later oldest time with the later file count (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') +
                N', covered_from expected ' +
                @xb_expected +
                N', got ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.covered_from'), N'missing') +
                N', files expected ' +
                CONVERT(nvarchar(20), @xb_files + 1) +
                N'): ' +
                ISNULL(LEFT(@xb_reason, 1000), N'no reason');

        THROW 51225, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 23: a roll of the files between the oldest event read and the events read makes the blocked process part judge coverage on a second read of the oldest event and of the file count', 0, 1) WITH NOWAIT;

    /*
    Case 24 (#597): a later run that lasts long enough to cover a failed step
    that left no outcome row is not that step's run. The clock is the one of
    case 21: the copy of the procedure, called once at 12:00Z on 2026-11-01,
    after every row below has ended. Eastern Standard Time repeats 01:00 to
    01:59 that day, and 01:xx is xx minutes past 05:00Z in the first pass and
    xx minutes past 06:00Z in the second.
    Job oer-test-written-covered: a step that fails at 01:20 (05:20Z or 06:20Z)
    for 1 minute in a run that left no outcome row, then a later run at 01:40
    that lasted 41 minutes and succeeded, with its own step row. The outcome
    row read as 05:40Z for 41 minutes starts before the step (06:20Z) and ends
    with it (06:21Z), so the two tests on the outcome row alone, its start and
    its end, give the step its outcome. But the later run's own step row lies
    between them, and it starts at 05:40Z, before the step ends, or at 06:40Z,
    after that run ends. The step has no_outcome.
    Job oer-test-written-covered-own: the same shape with the step in the run of
    the outcome row: the run starts at 01:10 and lasts 50 minutes, step one
    fails at 01:20 and step two runs after it to the end of the run, 02:00. The
    step has the outcome succeeded, so the rows between it and the outcome row
    do not turn away its own run.
    Job oer-test-written-covered-mixed: a run that starts at 01:50 in the first
    pass (05:50Z) and lasts 50 minutes. Step one fails at 01:05 in the second
    pass (06:05Z) and step two runs after it to the end of the run, 06:40Z. The
    outcome row reads as 05:50Z and the step rows as 06:05Z and 06:06Z, so the
    test holds only when the rows are tried under different instants. The step
    has the outcome succeeded.
    Job oer-test-written-covered-hourly: a job that runs at 01:20 every hour.
    Its run in the first pass (05:20Z) has a step that fails for 3 seconds and
    left no outcome row, and its run in the second pass (06:20Z) has a step that
    succeeds, and an outcome that succeeded after 8 seconds. Both runs have the
    same local times, so the later run's step row starts 3 seconds before the
    failed step ends and the step has no_outcome. A slack of 3 seconds or more
    gives the step the outcome of the later run, so this pins the slack of the
    order test from above (2 seconds, the whole seconds of run_time and
    run_duration).
    Job oer-test-written-covered-early: the slack from below. The run starts at
    01:10 and lasts 50 minutes, step one fails at 01:20:00 for 62 seconds and step
    two starts at 01:21:00, 2 seconds before step one ends. The step has the
    outcome succeeded, and a slack of 0 or 1 second turns its own run away. Step
    two runs to the end of the run, 02:00.
    Jobs with a later run of two steps, where each row of the later run fits the
    step alone but the rows do not follow one another (the order test, #597):
    Job oer-test-written-covered-steps: the step is the second step of a run
    whose first step ran 01:19:00 for 2 minutes and left no outcome row. The later
    run, at 01:19:00 in the second pass, has steps of 3 minutes and 65 minutes
    and an outcome row of 68 minutes. Row by row, step one of the later run fits
    at 06:19Z and step two at 05:22Z, the step's own end. The step has no_outcome.
    Job oer-test-written-covered-back: the step fails at 01:20 for 10 minutes. The
    later run is at 01:05 for 2 hours, with steps of 25 minutes and 95 minutes, the
    second at 01:30. Step one fits only at its second pass and step two only at
    its first. The step has no_outcome.
    Job oer-test-written-covered-overlap: the step fails at 01:10 for 1 minute.
    The later run is at 01:30 for 105 minutes, with steps of 45 and 60 minutes,
    the second at 01:15 (the second pass). Each fits alone, read at its second
    pass, but step two then starts an hour before step one ends. The step has
    no_outcome.
    Job oer-test-written-covered-chosen: a control for the instants a row is
    tried at. The run starts at 01:50 in the first pass (05:50Z) for 18 minutes.
    Step one fails at 01:52, step two runs at 01:53 for 10 minutes, step three
    runs at 01:03 (second pass) for 5 minutes, and the outcome succeeded. The
    rows between read as 05:53Z and 06:03Z, not as the later instants they are
    read as at 12:00Z. The step has the outcome succeeded.
    Job oer-test-written-covered-lordhowe: a clock change of 30 minutes. Lord
    Howe Standard Time repeats 01:30 to 01:59 on 2026-04-05, and is called at
    12:00Z that day with its own copy of the procedure. The step fails at 01:40
    for 1 minute and left no outcome row. The later run is at 01:38 (second
    pass) with steps of 4 and 30 minutes and an outcome row of 34 minutes. Row by
    row the later run fits the step, read as 14:40Z, but step one of that run
    then starts at 15:08Z and step two at 14:42Z. The step has no_outcome.
    */
    SELECT
        @case = 24;

    DECLARE
        @cv_job uniqueidentifier = NULL,
        @cv_own_job uniqueidentifier = NULL,
        @cv_mixed_job uniqueidentifier = NULL,
        @cv_hourly_job uniqueidentifier = NULL,
        @cv_early_job uniqueidentifier = NULL,
        @cv_steps_job uniqueidentifier = NULL,
        @cv_back_job uniqueidentifier = NULL,
        @cv_overlap_job uniqueidentifier = NULL,
        @cv_chosen_job uniqueidentifier = NULL,
        @cv_lh_job uniqueidentifier = NULL,
        @r_lh nvarchar(max) = NULL,
        @count_lh bigint = NULL;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-own',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_own_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-mixed',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_mixed_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-hourly',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_hourly_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-early',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_early_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-steps',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_steps_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-back',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_back_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-overlap',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_overlap_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-chosen',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_chosen_job OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-covered-lordhowe',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @cv_lh_job OUTPUT;

    /* INSERT with ORDER BY gives the identity values, instance_id, in that order */
    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = v.job_id,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = v.run_status,
        run_date = CONVERT(integer, CONVERT(char(8), CONVERT(datetime2(0), v.local_time), 112)),
        run_time = DATEPART(HOUR, CONVERT(datetime2(0), v.local_time)) * 10000 + DATEPART(MINUTE, CONVERT(datetime2(0), v.local_time)) * 100 + DATEPART(SECOND, CONVERT(datetime2(0), v.local_time)),
        run_duration = (v.seconds / 3600) * 10000 + (v.seconds % 3600 / 60) * 100 + v.seconds % 60,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, @cv_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 60),
            (2, @cv_job, 1, N'step one of the later run', 1, N'2026-11-01T01:40:00', 2460),
            (3, @cv_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:40:00', 2460),
            (4, @cv_own_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 60),
            (5, @cv_own_job, 2, N'step two', 1, N'2026-11-01T01:21:00', 2340),
            (6, @cv_own_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:10:00', 3000),
            (7, @cv_mixed_job, 1, N'step one', 0, N'2026-11-01T01:05:00', 60),
            (8, @cv_mixed_job, 2, N'step two', 1, N'2026-11-01T01:06:00', 2040),
            (9, @cv_mixed_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:50:00', 3000),
            (10, @cv_hourly_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 3),
            (11, @cv_hourly_job, 1, N'step one of the later run', 1, N'2026-11-01T01:20:00', 8),
            (12, @cv_hourly_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:20:00', 8),
            (13, @cv_early_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 62),
            (14, @cv_early_job, 2, N'step two', 1, N'2026-11-01T01:21:00', 2340),
            (15, @cv_early_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:10:00', 3000),
            (16, @cv_steps_job, 1, N'step one', 1, N'2026-11-01T01:19:00', 120),
            (17, @cv_steps_job, 2, N'step two', 0, N'2026-11-01T01:21:00', 60),
            (18, @cv_steps_job, 1, N'step one of the later run', 1, N'2026-11-01T01:19:00', 180),
            (19, @cv_steps_job, 2, N'step two of the later run', 1, N'2026-11-01T01:22:00', 3900),
            (20, @cv_steps_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:19:00', 4080),
            (21, @cv_back_job, 1, N'step one', 0, N'2026-11-01T01:20:00', 600),
            (22, @cv_back_job, 1, N'step one of the later run', 1, N'2026-11-01T01:05:00', 1500),
            (23, @cv_back_job, 2, N'step two of the later run', 1, N'2026-11-01T01:30:00', 5700),
            (24, @cv_back_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:05:00', 7200),
            (25, @cv_overlap_job, 1, N'step one', 0, N'2026-11-01T01:10:00', 60),
            (26, @cv_overlap_job, 1, N'step one of the later run', 1, N'2026-11-01T01:30:00', 2700),
            (27, @cv_overlap_job, 2, N'step two of the later run', 1, N'2026-11-01T01:15:00', 3600),
            (28, @cv_overlap_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:30:00', 6300),
            (29, @cv_chosen_job, 1, N'step one', 0, N'2026-11-01T01:52:00', 60),
            (30, @cv_chosen_job, 2, N'step two', 1, N'2026-11-01T01:53:00', 600),
            (31, @cv_chosen_job, 3, N'step three', 1, N'2026-11-01T01:03:00', 300),
            (32, @cv_chosen_job, 0, N'(Job outcome)', 1, N'2026-11-01T01:50:00', 1080),
            (33, @cv_lh_job, 1, N'step one', 0, N'2026-04-05T01:40:00', 60),
            (34, @cv_lh_job, 1, N'step one of the later run', 1, N'2026-04-05T01:38:00', 240),
            (35, @cv_lh_job, 2, N'step two of the later run', 1, N'2026-04-05T01:42:00', 1800),
            (36, @cv_lh_job, 0, N'(Job outcome)', 1, N'2026-04-05T01:38:00', 2040)
    ) AS v (n, job_id, step_id, step_name, run_status, local_time, seconds)
    ORDER BY
        v.n;

    SELECT
        @clock_now = '2026-11-01T12:00:00',
        @clock_since = N'2026-11-01T04:00:00Z';

    SELECT
        @clock_sql = REPLACE(@clock_def, @clock_marker, N'@now_utc datetime2(3) = ''' + CONVERT(nvarchar(30), @clock_now, 126) + N'''');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_fixed_clock;

    EXECUTE sys.sp_executesql
        @clock_sql;

    EXECUTE dbo.oer_test_reader_fixed_clock
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Eastern Standard Time',
        @since = @clock_since,
        @output = 'none',
        @result_json = @r OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_fixed_clock;

    /*
    The Lord Howe job is read on its own day: the procedure reads back no more
    than 31 days, so this copy has the clock of 2026-04-05 at 12:00Z
    */
    SELECT
        @clock_sql = REPLACE(@clock_def, @clock_marker, N'@now_utc datetime2(3) = ''2026-04-05T12:00:00''');

    EXECUTE sys.sp_executesql
        @clock_sql;

    EXECUTE dbo.oer_test_reader_fixed_clock
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Lord Howe Standard Time',
        @since = N'2026-04-04T12:00:00Z',
        @output = 'none',
        @result_json = @r_lh OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_fixed_clock;

    /* Every event of the jobs is pinned: the kind, the step and the outcome of each, and nothing else */
    SELECT
        @fail_message = NULL;

    SELECT
        @fail_message =
            ISNULL(@fail_message + N'; ', N'') + w.job_name + N' ' + w.kind + N' ' + w.step_name + N': wanted ' + w.job_outcome + N', got ' +
            ISNULL(e.job_outcome, N'not listed')
    FROM
    (
        VALUES
            (N'oer-test-written-covered', 'step_failed', N'step one', 'no_outcome', 'eastern'),
            (N'oer-test-written-covered-own', 'step_failed', N'step one', 'succeeded', 'eastern'),
            (N'oer-test-written-covered-mixed', 'step_failed', N'step one', 'succeeded', 'eastern'),
            (N'oer-test-written-covered-hourly', 'step_failed', N'step one', 'no_outcome', 'eastern'),
            (N'oer-test-written-covered-early', 'step_failed', N'step one', 'succeeded', 'eastern'),
            (N'oer-test-written-covered-steps', 'step_failed', N'step two', 'no_outcome', 'eastern'),
            (N'oer-test-written-covered-back', 'step_failed', N'step one', 'no_outcome', 'eastern'),
            (N'oer-test-written-covered-overlap', 'step_failed', N'step one', 'no_outcome', 'eastern'),
            (N'oer-test-written-covered-chosen', 'step_failed', N'step one', 'succeeded', 'eastern'),
            (N'oer-test-written-covered-lordhowe', 'step_failed', N'step one', 'no_outcome', 'lordhowe')
    ) AS w (job_name, kind, step_name, job_outcome, zone)
    LEFT JOIN
    (
        SELECT
            zone = 'eastern',
            job_name = e.job_name,
            kind = e.kind,
            step_name = e.step_name,
            job_outcome = e.job_outcome
        FROM OPENJSON(@r, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            step_name sysname '$.step_name',
            job_outcome varchar(20) '$.job_outcome'
        ) AS e

        UNION ALL

        SELECT
            zone = 'lordhowe',
            job_name = e.job_name,
            kind = e.kind,
            step_name = e.step_name,
            job_outcome = e.job_outcome
        FROM OPENJSON(@r_lh, '$.parts.failed_jobs.events')
        WITH
        (
            kind varchar(20) '$.kind',
            job_name sysname '$.job_name',
            step_name sysname '$.step_name',
            job_outcome varchar(20) '$.job_outcome'
        ) AS e
    ) AS e
      ON  e.zone = w.zone
      AND e.job_name = w.job_name
      AND e.kind = w.kind
      AND e.step_name = w.step_name
    WHERE e.job_outcome IS NULL
    OR    e.job_outcome <> w.job_outcome;

    SELECT
        @count = COUNT_BIG(*)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        job_name sysname '$.job_name'
    ) AS e
    WHERE e.job_name LIKE N'oer-test-written-covered%';

    SELECT
        @count_lh = COUNT_BIG(*)
    FROM OPENJSON(@r_lh, '$.parts.failed_jobs.events')
    WITH
    (
        job_name sysname '$.job_name'
    ) AS e
    WHERE e.job_name = N'oer-test-written-covered-lordhowe';

    IF @fail_message IS NOT NULL
    OR ISNULL(@count, 0) <> 9
    OR ISNULL(@count_lh, 0) <> 1
    BEGIN
        SELECT
            @fail_message =
                N'case 24: a failed step was not matched to the outcome of its own run, with the clock at 12:00Z and a later run that covers the step (events listed for the nine Eastern jobs: ' +
                ISNULL(CONVERT(nvarchar(11), @count), N'NULL') + N', for the Lord Howe job: ' + ISNULL(CONVERT(nvarchar(11), @count_lh), N'NULL') + N'): ' + ISNULL(@fail_message, N'none differ');

        THROW 51240, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 24: a failed step whose run left no outcome row takes no outcome from a later run that lasts long enough to cover it, whatever the order of its rows, and a step has the outcome of its own run when other steps of that run lie between them', 0, 1) WITH NOWAIT;

    /*
    Case 25 (#629): the deadlock part reads the oldest event from the first
    file that holds an event, and the files are read in the order they were
    made. system_health has one file on a fresh instance, so the test builds
    its own session: error_reported events, partitioned per CPU, with an
    infinite dispatch latency and 8 MB files (a file must be at least twice the memory of the session), which is how later files come to
    hold events older than the first file's. The test makes copies of the
    installed procedure, as cases 22 and 23 do, that read this session where
    the original reads system_health and error_reported where it reads
    xml_deadlock_report. A window that starts before the oldest event is then
    not_collected from the oldest event of the file that was made first, which
    is never earlier than the oldest event of every file. The second copy also
    sees a roll between its reads, with the second read of the oldest event 7
    minutes later, so the read after a roll is checked too. A reader that
    takes the newest file gives the oldest time of that file, so it fails.
    Whether a later file holds an older event depends on the CPUs the writer
    ran on, so the test only reports it.
    */
    SELECT
        @case = 25;

    DECLARE
        @xo_marker_name nvarchar(100) = N'N''system_health''',
        @xo_marker_event nvarchar(100) = N'N''xml_deadlock_report''',
        @xo_sql nvarchar(max) = NULL,
        @xo_sql_roll nvarchar(max) = NULL,
        @xo_file nvarchar(400) = NULL,
        @xo_pattern nvarchar(400) = NULL,
        @xo_files bigint = 0,
        @xo_events bigint = 0,
        @xo_prior bigint = -1,
        @xo_waited integer = 0,
        @xo_loop integer = 0,
        @xo_batch_end integer = 0,
        @xo_msg nvarchar(2000) = REPLICATE(CONVERT(nvarchar(max), N'oer test: this error fills the files of oer_test_order. '), 30),
        @xo_true_oldest datetime2(3) = NULL,
        @xo_first_oldest datetime2(3) = NULL,
        @xo_later_older bigint = NULL,
        @xo_expected varchar(40) = NULL,
        @xo_since nvarchar(40) = NULL,
        @xo_r nvarchar(max) = NULL,
        @xo_issued datetime2(3) = NULL,
        @xo_cut bigint = NULL,
        @xo_files2 bigint = 0,
        @xo_run_oldest datetime2(3) = NULL,
        @xo_covered datetime2(3) = NULL,
        @xo_gain_ms bigint = NULL,
        @xo_batches integer = 0,
        @xo_create datetime2(3) = NULL,
        @xo_c datetime2(3) = NULL,
        @xo_cur datetime2(3) = NULL,
        @xo_start datetime2(3) = NULL,
        @xo_mode integer = NULL,
        @xo_cur_oldest datetime2(3) = NULL,
        @xo_note nvarchar(1200) = NULL;

    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_marker_name, N''))) / LEN(@xo_marker_name) < 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_marker_event, N''))) / LEN(@xo_marker_event) < 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xr_name_marker, N''))) / LEN(@xr_name_marker) <> 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xr_time_marker, N''))) / LEN(@xr_time_marker) <> 3
    BEGIN
        THROW 51250, N'case 25: the installed procedure does not name system_health and xml_deadlock_report, or has no single roll check and second oldest read, so the test cannot make its copies.', 1;
    END;

    SET @sql = N'
CREATE EVENT SESSION
    oer_test_order
ON SERVER
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51998
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_order_' + CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())) + N'.xel'',
            max_file_size = 8,
            max_rollover_files = 100
    )
WITH
    (MAX_MEMORY = 4096 KB, MAX_DISPATCH_LATENCY = INFINITE, MEMORY_PARTITION_MODE = PER_CPU, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @sql = N'';

    ALTER EVENT SESSION oer_test_order ON SERVER STATE = START;

    SELECT
        @xo_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_order'
    AND   t.target_name = N'event_file';

    SELECT
        @xo_pattern = LEFT(@xo_file, LEN(@xo_file) - CHARINDEX(N'_', REVERSE(@xo_file))) + N'_*.xel';

    /*
    Events are written in batches until at least 3 files hold one. The size
    of an event differs between builds, so no fixed count is sure to fill 3
    files, and the loop stops at 20000 events.
    */
    WHILE @xo_files < 3
    AND   @xo_loop < 20000
    BEGIN
        SELECT
            @xo_batch_end = @xo_loop + 500;

        WHILE @xo_loop < @xo_batch_end
        BEGIN
            BEGIN TRY
                THROW 51998, @xo_msg, 1;
            END TRY
            BEGIN CATCH
                SELECT
                    @xo_loop += 1;
            END CATCH;
        END;

        WAITFOR DELAY '00:00:01';

        SELECT
            @xo_files = COUNT_BIG(DISTINCT f.file_name)
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f;
    END;

    /* The files are read when two reads 2 seconds apart agree, so that no late flush moves an oldest time */
    WHILE @xo_waited < 10
    AND   @xo_events <> @xo_prior
    BEGIN
        SELECT
            @xo_prior = @xo_events,
            @xo_waited += 1;

        WAITFOR DELAY '00:00:02';

        SELECT
            @xo_files = COUNT_BIG(DISTINCT f.file_name),
            @xo_events = COUNT_BIG(*)
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f;
    END;

    IF @xo_files < 3
    OR @xo_events <> @xo_prior
    BEGIN
        THROW 51251, N'case 25: the instance, not the reader: the session oer_test_order did not settle on 3 files that hold an event, so the test has no files to read the order of.', 1;
    END;

    /* The first file made is the one with the lowest number in its name, among the files that hold an event */
    SELECT TOP (1)
        @xo_first_oldest = o.oldest_utc
    FROM
    (
        SELECT
            oldest_utc = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
            made = TRY_CONVERT(bigint, REPLACE(RIGHT(f.file_name, CHARINDEX(N'_', REVERSE(f.file_name)) - 1), N'.xel', N''))
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f
        GROUP BY
            f.file_name
    ) AS o
    ORDER BY
        o.made;

    SELECT
        @xo_true_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
        @xo_later_older = COUNT_BIG(CASE WHEN CONVERT(datetime2(3), f.timestamp_utc) < @xo_first_oldest THEN 1 END)
    FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f;

    SELECT
        @xo_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_order');

    SELECT
        @xo_sql = REPLACE(@xo_sql, @xo_marker_name, N'N''oer_test_order''');

    SELECT
        @xo_sql = REPLACE(@xo_sql, @xo_marker_event, N'N''error_reported''');

    SELECT
        @xo_sql_roll = REPLACE(@xo_sql, N'dbo.oer_test_reader_order', N'dbo.oer_test_reader_order_rolled');

    SELECT
        @xo_sql_roll = REPLACE(@xo_sql_roll, @xr_name_marker, N'@sh_file_before = N''not the current file'';');

    SELECT
        @xo_sql_roll = REPLACE(@xo_sql_roll, @xr_time_marker, N'@sh_oldest_again = DATEADD(MINUTE, 7, CONVERT(datetime2(3), MIN(f.timestamp_utc)))');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order;
    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_rolled;

    EXECUTE sys.sp_executesql
        @xo_sql;

    EXECUTE sys.sp_executesql
        @xo_sql_roll;

    /*
    More files until the file written to now is 1 second or more after c (#17), so that the
    window at the oldest event of the first file below is checked at a large gain too, and a
    start floored at the current file (plant 75) cannot pass as the rule. The cap is 60 seconds.
    */
    EXECUTE #oer_test_grow_current_file
        @session = N'oer_test_order',
        @cap_seconds = 60,
        @batches = @xo_batches OUTPUT;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @xo_true_oldest), 126) + N'Z';

    EXECUTE dbo.oer_test_reader_order
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xo_expected = REPLACE(CONVERT(varchar(23), @xo_first_oldest, 121), ' ', 'T') + '+00:00';

    /*
    The window starts before every event of the files, so the part is not_collected and covered
    from the later of the oldest event of the files and the start of the session (#123). The
    session was restarted to make the files, and its start by the rule of the reader can read
    later than the oldest event of the first file, so the test reads the start as the checks
    below do (#oer_test_expected_start) and expects:
      mode 0, the start is before the oldest event of the first file: that oldest event;
      mode 1, the start is more than 250 ms after it: the start, within 250 ms;
      mode 3, between the two (from 20 ms before to 250 ms after): either answer;
      mode 2, the start cannot be read by the rule: only the status is checked, with a SKIP line.
    What the check is for stays: the reader reads the oldest file of the run and not only the file
    written to now. A reader that takes the oldest event of the current file (plant 56) states the
    current file's oldest event, which is seconds after both answers above, so it fails here
    whenever the two can be told apart. Where the later of the start and the first oldest event
    is within 250 ms of the oldest event of the current file, they cannot be, and the test prints
    a SKIP line for that part.
    */
    SELECT TOP (1)
        @xo_cur_oldest = o.oldest_utc
    FROM
    (
        SELECT
            oldest_utc = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
            made = TRY_CONVERT(bigint, REPLACE(RIGHT(f.file_name, CHARINDEX(N'_', REVERSE(f.file_name)) - 1), N'.xel', N''))
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f
        GROUP BY
            f.file_name
    ) AS o
    ORDER BY
        o.made DESC;

    EXECUTE #oer_test_expected_start
        @session = N'oer_test_order',
        @create_utc = @xo_create OUTPUT,
        @gain_ms = @xo_gain_ms OUTPUT,
        @c_utc = @xo_c OUTPUT,
        @file_utc = @xo_cur OUTPUT,
        @start_utc = @xo_start OUTPUT;

    SELECT
        @xo_mode =
            CASE
                WHEN @xo_start IS NULL
                OR @xo_cur IS NULL
                OR @xo_gain_ms IS NULL
                OR (@xo_c IS NOT NULL AND @xo_c > DATEADD(MILLISECOND, -250, @xo_cur))
                THEN 2
                WHEN @xo_start > DATEADD(MILLISECOND, 250, @xo_first_oldest) THEN 1
                WHEN @xo_start > DATEADD(MILLISECOND, -20, @xo_first_oldest) THEN 3
                ELSE 0
            END,
        @xo_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126);

    IF @xo_mode = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 25: the oldest time of the deadlock part is checked on its status only: the start by the rule cannot be told from a start floored at the current file here (no time zone name, or c within 250 ms of that file)', 0, 1) WITH NOWAIT;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR (@xo_mode = 0 AND ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> @xo_expected)
    OR (@xo_mode = 1 AND ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) > 250)
    OR (@xo_mode = 3
        AND ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> @xo_expected
        AND ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) > 250)
    BEGIN
        SELECT
            @fail_message =
                N'case 25: the deadlock part did not take its oldest time from the first file made, or the start of the session if that is later (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' +
                CASE
                    WHEN @xo_mode = 1 THEN N'the start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing')
                    WHEN @xo_mode = 3 THEN @xo_expected + N' or the start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing') + N' within 250 ms'
                    ELSE @xo_expected
                END +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', oldest event of all the files ' + REPLACE(CONVERT(varchar(23), @xo_true_oldest, 121), ' ', 'T') + '+00:00' + N').';

        THROW 51252, @fail_message, 1;
    END;

    IF @xo_mode = 2
    OR @xo_cur_oldest IS NULL
    OR ABS(DATEDIFF_BIG(MILLISECOND, CASE WHEN @xo_start > @xo_first_oldest THEN @xo_start ELSE @xo_first_oldest END, @xo_cur_oldest)) <= 250
    BEGIN
        IF @xo_mode <> 2
        BEGIN
            SELECT
                @skipped += 1;

            RAISERROR(N'SKIP case 25: whether the deadlock part reads the oldest file of the run is not checked: the later of the start and the oldest event of the first file is within 250 ms of the oldest event of the file written to now, so the two cannot be told apart here', 0, 1) WITH NOWAIT;
        END;
    END;
    ELSE
    IF ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_cur_oldest)) <= 250
    BEGIN
        SELECT
            @fail_message =
                N'case 25: the deadlock part took its oldest time from the file written to now, not from the first file made (covered_from ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', oldest event of the file written to now ' + REPLACE(CONVERT(varchar(23), @xo_cur_oldest, 121), ' ', 'T') + '+00:00' +
                N', oldest event of the first file ' + REPLACE(CONVERT(varchar(23), @xo_first_oldest, 121), ' ', 'T') + '+00:00' +
                N', start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing') + N').';

        THROW 51252, @fail_message, 1;
    END;

    /*
    A window whose @since falls inside an older file of the run (#735, round 2).
    The session made 3 or more files since it started, and the window starts at the
    oldest event of the first of them, so the files hold every event of it, and the
    file the session writes to now was made after @since. The start is the later of
    create_time and the time in the name of the FIRST file of the run, which is at
    or before @since, so the part answers covered from @since. A start taken from
    the file the session writes to now is after @since and answers not_collected
    for a window the files hold in full.
    */
    SELECT
        @xo_since = CONVERT(nvarchar(30), @xo_first_oldest, 126) + N'Z';

    EXECUTE dbo.oer_test_reader_order
        @since = @xo_since,
        @output = 'none',
        @result_json = @r OUTPUT;

    /*
    The expected start is read by the rule of the reader (#730): c and the time of the
    file written to now are read here, and the part must state that start within 250 ms.
    The check is skipped, with a SKIP line, only where the rule cannot be told from a start
    floored at the current file (the rule of 4db539e): no time zone name, or c within 250 ms
    of the current file. After a roll the current file is seconds newer than c, so on a build
    whose gain is 0.5 s the check runs. Where the start is from 20 ms before @since to 250 ms
    after it, the reader may answer covered from @since or not_collected from its own read of
    the start, so either passes and anything else fails (mode 3): a start floored at the
    current file (plant 75) is seconds off both, and a skip there let it pass at a gain of 255 ms.
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_order',
        @create_utc = @xo_create OUTPUT,
        @gain_ms = @xo_gain_ms OUTPUT,
        @c_utc = @xo_c OUTPUT,
        @file_utc = @xo_cur OUTPUT,
        @start_utc = @xo_start OUTPUT;

    SELECT
        @xo_mode =
            CASE
                WHEN @xo_start IS NULL
                OR @xo_cur IS NULL
                OR @xo_gain_ms IS NULL
                OR (@xo_c IS NOT NULL AND @xo_c > DATEADD(MILLISECOND, -250, @xo_cur))
                THEN 2
                WHEN @xo_start > DATEADD(MILLISECOND, 250, @xo_first_oldest) THEN 1
                WHEN @xo_start > DATEADD(MILLISECOND, -20, @xo_first_oldest) THEN 3 /*the band around the window: either answer (#17)*/
                ELSE 0
            END,
        @xo_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

    SELECT
        @xo_note =
            N'INFO case 25 (window at the oldest event of the first file): gain ' + ISNULL(CONVERT(varchar(20), @xo_gain_ms), N'(none)') +
            N' ms, create_time ' + ISNULL(CONVERT(varchar(23), @xo_create, 121), N'(none)') +
            N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'(none)') +
            N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'(none)') +
            N', start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'(none)') +
            N', @since ' + ISNULL(CONVERT(varchar(23), @xo_first_oldest, 121), N'(none)');

    RAISERROR(N'%s', 0, 1, @xo_note) WITH NOWAIT;

    IF @xo_mode = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 25: a window at the oldest event of the first file, not checked: the start by the rule cannot be told from a start floored at the current file here (no time zone name, or c within 250 ms of that file)', 0, 1) WITH NOWAIT;
    END;

    IF (@xo_mode = 0
        AND
        (
             ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
          OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> REPLACE(CONVERT(varchar(23), @xo_first_oldest, 121), ' ', 'T') + '+00:00'
        ))
    OR (@xo_mode = 1
        AND
        (
             ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
          OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) > 250
        ))
    OR (@xo_mode = 3
        AND NOT
        (
            (
                 ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') IN ('ok', 'empty')
             AND ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = REPLACE(CONVERT(varchar(23), @xo_first_oldest, 121), ' ', 'T') + '+00:00'
            )
            OR
            (
                 ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') = 'not_collected'
             AND ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) <= 250
            )
        ))
    BEGIN
        SELECT
            @fail_message =
                N'case 25: a window that starts inside an older file of the run, at the oldest event of its first file, did not get the answer of the rule (the start by the rule ' +
                ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing') + N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'none') + N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'none') +
                N'; status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' + CASE WHEN @xo_mode = 0 THEN REPLACE(CONVERT(varchar(23), @xo_first_oldest, 121), ' ', 'T') + '+00:00' WHEN @xo_mode = 3 THEN N'@since, or the start by the rule within 250 ms' ELSE N'the start by the rule' END +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', reason ' + ISNULL(CONVERT(nvarchar(600), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'missing') + N').';

        THROW 51257, @fail_message, 1;
    END;

    /*
    The two readings of the start that no other check reaches (#17). Both use the window
    of the check above (@since at the oldest event of the first file) and the files the
    session wrote, and each runs a copy of the installed procedure.

    First, the fallback with no time zone name (before SQL Server 2022 with no
    @server_time_zone): the copy sets @time_zone to NULL, so the gain is not read, and the
    start must be the later of create_time and the time in the name of the current file.
    That file is seconds after @since, so the part must be not_collected from the file time.
    A reader that reads no start without a gain takes create_time, which is not after @since,
    and answers covered. Skipped, with a SKIP line, when the current file is 1 second or less
    after @since, since the two starts are then too close to tell apart.

    Second, the gain in UTC: the copy takes the instance start from a fixed local time in a
    fixed zone (UTC+9, no daylight saving), the tick count from the clock of the instance
    plus a gain of its own, and create_time from a fixed time of its own (#144). The local
    time of the instance start is 9 hours ahead of the UTC time it names, so a reader that
    takes it as UTC reads a gain 9 hours too large, and a reader that converts the wrong way
    reads no gain. In both the start is the time in the name of the current file, and the
    rule gives create_time plus the gain of the copy, which the test puts halfway from the
    oldest event of the first file to the current file, so it is at least 1 second from
    both. The CI clock is UTC, where local time and UTC are the same, so no other check can
    tell the two apart.
    create_time is fixed because the copy is checked against create_time plus a gain that
    it makes up, and a create_time read from the server is not steady: on the Linux build of
    the CI container the server derives it from the tick count and the clock each time it is
    read, and a read seconds later was hundreds of milliseconds earlier in a run whose gain
    had grown to tens of seconds (#144). The real gain moves with it, so the start of the
    real reader stays put, but a gain that the copy makes up does not, and an expected start
    from an earlier read of create_time failed a reader that was right. A fixed create_time,
    read as UTC by the reader as it is on a clock that is UTC, also needs no UTC clock on
    the server, so the check runs on every server and prints no SKIP line.
    */
    DECLARE
        @xo_nz_z_marker nvarchar(100) = N'/* The problems as a JSON array of strings, or NULL when there is none */',
        @xo_nz_t_marker nvarchar(100) = N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)',
        @xo_nz_s_marker nvarchar(100) = N'i.sqlserver_start_time',
        @xo_nz_c_marker nvarchar(100) = N'@sh_session_time = s.create_time,',
        @xo_nz_target datetime2(3) = NULL,
        @xo_nz_create datetime2(3) = NULL,
        @xo_nz_gain bigint = NULL,
        @xo_nz_c datetime2(3) = NULL,
        @xo_nz_cur datetime2(3) = NULL,
        @xo_nz_start datetime2(3) = NULL,
        @xo_nz_expected datetime2(3) = NULL,
        @xo_nz_g bigint = NULL,
        @xo_nz_fixed_utc datetime2(3) = DATEADD(DAY, -1, CONVERT(datetime2(3), SYSUTCDATETIME())),
        @xo_nz_sql nvarchar(max) = NULL,
        @xo_nz_covered datetime2(3) = NULL;

    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_nz_z_marker, N''))) / LEN(@xo_nz_z_marker) <> 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_nz_t_marker, N''))) / LEN(@xo_nz_t_marker) <> 2
    OR (LEN(REPLACE(@xr_def, @xo_nz_t_marker, N'')) - LEN(REPLACE(REPLACE(@xr_def, @xo_nz_t_marker, N''), @xo_nz_s_marker, N''))) / LEN(@xo_nz_s_marker) < 6
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_nz_c_marker, N''))) / LEN(@xo_nz_c_marker) <> 1
    BEGIN
        THROW 51273, N'case 25: the installed procedure has not the one comment before the problems, the two tick count readings, the instance start in the two gain readings, or the one read of create_time for system_health that the test needs to make its copies of the time zone and the gain.', 1;
    END;

    EXECUTE #oer_test_expected_start
        @session = N'oer_test_order',
        @create_utc = @xo_nz_create OUTPUT,
        @gain_ms = @xo_nz_gain OUTPUT,
        @c_utc = @xo_nz_c OUTPUT,
        @file_utc = @xo_nz_cur OUTPUT,
        @start_utc = @xo_nz_start OUTPUT;

    SELECT
        @xo_nz_sql = REPLACE(@xo_sql, N'dbo.oer_test_reader_order', N'dbo.oer_test_reader_order_nozone');

    SELECT
        @xo_nz_sql = REPLACE(@xo_nz_sql, @xo_nz_z_marker, N'SELECT @time_zone = NULL; ' + @xo_nz_z_marker);

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_nozone;

    EXECUTE sys.sp_executesql
        @xo_nz_sql;

    EXECUTE dbo.oer_test_reader_order_nozone
        @since = @xo_since,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xo_nz_expected = CASE WHEN @xo_nz_cur > @xo_nz_create THEN @xo_nz_cur ELSE @xo_nz_create END,
        @xo_nz_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

    IF @xo_nz_cur IS NULL
    OR @xo_nz_create IS NULL
    OR @xo_nz_cur <= DATEADD(MILLISECOND, 1000, @xo_first_oldest)
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 25: with no time zone name, a window at the oldest event of the first file, not checked: the current file is 1 second or less after @since, or has no time in its name, so the two starts cannot be told apart', 0, 1) WITH NOWAIT;
    END;
    ELSE
    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_nz_covered, @xo_nz_expected)), 2000000) > 250
    BEGIN
        SELECT
            @fail_message =
                N'case 25: with no time zone name, a window at the oldest event of the first file was not not_collected from the later of create_time and the current file (create_time ' +
                ISNULL(CONVERT(varchar(23), @xo_nz_create, 121), N'missing') + N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_nz_cur, 121), N'missing') +
                N', @since ' + CONVERT(varchar(23), @xo_first_oldest, 121) +
                N'; status ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' + ISNULL(CONVERT(varchar(23), @xo_nz_expected, 121), N'missing') +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', reason ' + ISNULL(CONVERT(nvarchar(600), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'missing') + N').';

        THROW 51271, @fail_message, 1;
    END;

    DROP PROCEDURE dbo.oer_test_reader_order_nozone;

    /*
    The start of the copy, put halfway from the oldest event of the first file (@since) to the
    file the session writes to now, so that it is at least 1 second after @since and at least
    1 second before that file. The case writes events in batches a second apart until 3 files
    hold one, so the two are seconds apart on every build: a gap under 2 seconds is the
    instance, not the reader, and stops the case rather than skipping the check (#144).
    create_time of the copy is that start less the gain of the copy.
    */
    IF @xo_nz_cur IS NULL
    OR DATEDIFF_BIG(MILLISECOND, @xo_first_oldest, @xo_nz_cur) < 2000
    BEGIN
        THROW 51274, N'case 25: the instance, not the reader: the file the session oer_test_order writes to now has no time in its name, or is less than 2 seconds after the oldest event of the first file, so the test has no start to put between the two for the copy of the gain in UTC.', 1;
    END;

    SELECT
        @xo_nz_g = 5000,
        @xo_nz_target = DATEADD(MILLISECOND, CONVERT(integer, DATEDIFF_BIG(MILLISECOND, @xo_first_oldest, @xo_nz_cur) / 2), @xo_first_oldest);

    SELECT
        @xo_nz_expected = @xo_nz_target;

    SELECT
        @xo_nz_sql = REPLACE(@xo_sql, N'dbo.oer_test_reader_order', N'dbo.oer_test_reader_order_utcgain');

    SELECT
        @xo_nz_sql =
            REPLACE
            (
                @xo_nz_sql,
                @xo_nz_t_marker,
                N'(DATEDIFF_BIG(MILLISECOND, CONVERT(datetime2(3), N''' +
                REPLACE(CONVERT(varchar(23), @xo_nz_fixed_utc, 121), ' ', 'T') +
                N''', 126), SYSUTCDATETIME()) + ' + CONVERT(nvarchar(20), @xo_nz_g) + N')'
            );

    SELECT
        @xo_nz_sql =
            REPLACE
            (
                @xo_nz_sql,
                @xo_nz_s_marker,
                N'CONVERT(datetime2(3), N''' +
                REPLACE(CONVERT(varchar(23), DATEADD(HOUR, 9, @xo_nz_fixed_utc), 121), ' ', 'T') +
                N''', 126)'
            );

    SELECT
        @xo_nz_sql =
            REPLACE
            (
                @xo_nz_sql,
                @xo_nz_c_marker,
                N'@sh_session_time = CONVERT(datetime2(3), N''' +
                REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, CONVERT(integer, 0 - @xo_nz_g), @xo_nz_target), 121), ' ', 'T') +
                N''', 126),'
            );

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_utcgain;

    EXECUTE sys.sp_executesql
        @xo_nz_sql;

    EXECUTE dbo.oer_test_reader_order_utcgain
        @since = @xo_since,
        @server_time_zone = N'Tokyo Standard Time',
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xo_nz_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_nz_covered, @xo_nz_expected)), 2000000) > 250
    BEGIN
        SELECT
            @fail_message =
                N'case 25: a gain read from an instance start at a fixed local time in a UTC+9 zone was not taken in UTC, so the start was not create_time plus the gain (create_time of the copy ' +
                CONVERT(varchar(23), DATEADD(MILLISECOND, CONVERT(integer, 0 - @xo_nz_g), @xo_nz_target), 121) +
                N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_nz_cur, 121), N'missing') +
                N', gain of the copy ' + CONVERT(varchar(20), @xo_nz_g) + N' ms, @since ' + CONVERT(varchar(23), @xo_first_oldest, 121) +
                N'; status ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' + ISNULL(CONVERT(varchar(23), @xo_nz_expected, 121), N'missing') +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', reason ' + ISNULL(CONVERT(nvarchar(600), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'missing') + N').';

        THROW 51272, @fail_message, 1;
    END;

    DROP PROCEDURE dbo.oer_test_reader_order_utcgain;

    /*
    The gain at an instance start where the offset changes within the hour after it (#157, #176).
    The copy above has a zone with no daylight saving, so the offset at the instance start
    and the offset an hour later are the same, and a reader that takes only one of them gives
    the same gain as the reader that takes the smaller of the two. These three copies put the
    instance start at a fixed local time in a fixed zone of a fixed past year, where AT TIME
    ZONE reads one offset at the start and another an hour after it. The reader takes the
    smaller, so its start is the local time less the smaller offset, and each copy puts the
    tick count at the clock from that start plus the same gain of its own as above. A reader
    that takes the larger offset converts the local time an hour early, and reads a gain an
    hour smaller than the gain of the copy, which is below zero, so the reader reads no gain.
    With a zone name and no gain its start is create_time, which is the gain of the copy
    (5000 ms) before the start by the rule, more than the tolerance of 250 ms.
      1. 02:30 on 2023-10-29 in W. Europe Standard Time, the first pass of the hour that
         daylight saving repeats: 120 minutes at the start, 60 an hour later. Catches a reader
         that takes only the offset at the start (plant 83).
      2. 01:30 on 2023-03-26 in W. Europe Standard Time, half an hour before daylight saving
         starts: 60 minutes at the start, 120 an hour later. Catches a reader that takes only
         the offset an hour later (plant 84), which copy 1 cannot, since there the offset an
         hour later is the smaller one.
      3. 02:30 on 2023-04-02 in AUS Eastern Standard Time, the same change as copy 1 in the
         southern hemisphere, in April: 660 minutes at the start, 600 an hour later.
    A reader that takes the offset of now in the zone (plant 85) is caught by a copy whose
    smaller offset is not the one in force now: in W. Europe the offset of now is 60 in
    northern winter (the right one for both copies 1 and 2) and 120 in northern summer, so
    copies 1 and 2 catch it only in summer; in AUS Eastern it is 660 in northern winter and
    600 in northern summer, so copy 3 catches it only in winter. Copies 1 and 2 with copy 3
    catch it in every season. The check reads the offset in the zone for a fixed January and
    a fixed July date (not the clock of the server, which is one season only), prints for
    each copy which of the two it catches, and stops the case if a season has no copy.
    The two offsets of each copy are read from the server first, and a server where they do
    not differ, or differ the other way round, stops the case, since the copy would then check
    something else than it says (the instance, not the reader).
    The zones are east of UTC at every date, on purpose: the reader takes the later of
    create_time converted from local time and create_time as it stands, and east of UTC the
    second is the later, so the fixed create_time of the copy is the start it names on any
    server clock, as in the copy above. A zone west of UTC would convert it forward by its
    offset.
    */
    DECLARE
        @xo_dst table
        (
            id integer NOT NULL PRIMARY KEY,
            what nvarchar(100) NOT NULL,
            zone sysname NOT NULL,
            local_start datetime2(3) NOT NULL,
            smaller_at_start bit NOT NULL,
            error_number integer NOT NULL,
            at_start integer NULL,
            later integer NULL,
            smaller integer NULL,
            winter_now integer NULL,
            summer_now integer NULL
        );

    INSERT
        @xo_dst (id, what, zone, local_start, smaller_at_start, error_number)
    VALUES
        (1, N'the autumn change in W. Europe', N'W. Europe Standard Time', CONVERT(datetime2(3), N'2023-10-29T02:30:00', 126), 0, 51275),
        (2, N'the spring change in W. Europe', N'W. Europe Standard Time', CONVERT(datetime2(3), N'2023-03-26T01:30:00', 126), 1, 51277),
        (3, N'the autumn change in AUS Eastern, in April', N'AUS Eastern Standard Time', CONVERT(datetime2(3), N'2023-04-02T02:30:00', 126), 0, 51278);

    UPDATE
        d
    SET
        d.at_start = DATEPART(TZOFFSET, d.local_start AT TIME ZONE d.zone),
        d.later = DATEPART(TZOFFSET, DATEADD(HOUR, 1, d.local_start) AT TIME ZONE d.zone),
        d.winter_now = DATEPART(TZOFFSET, CONVERT(datetimeoffset(0), N'2024-01-15T12:00:00+00:00') AT TIME ZONE d.zone),
        d.summer_now = DATEPART(TZOFFSET, CONVERT(datetimeoffset(0), N'2024-07-15T12:00:00+00:00') AT TIME ZONE d.zone)
    FROM @xo_dst AS d;

    UPDATE
        d
    SET
        d.smaller = CASE WHEN d.at_start < d.later THEN d.at_start ELSE d.later END
    FROM @xo_dst AS d;

    IF EXISTS
    (
        SELECT
            1
        FROM @xo_dst AS d
        WHERE d.at_start IS NULL
        OR    d.later IS NULL
        OR    (d.smaller_at_start = 1 AND d.at_start >= d.later)
        OR    (d.smaller_at_start = 0 AND d.at_start <= d.later)
    )
    BEGIN
        SELECT
            @fail_message =
                N'case 25: the instance, not the reader: in ' + d.zone + N' the offset at ' + CONVERT(varchar(23), d.local_start, 121) +
                N' (' + ISNULL(CONVERT(varchar(11), d.at_start), N'missing') + N' minutes) is not ' +
                CASE WHEN d.smaller_at_start = 1 THEN N'smaller' ELSE N'larger' END +
                N' than the offset an hour later (' + ISNULL(CONVERT(varchar(11), d.later), N'missing') +
                N' minutes), so the test has no instance start where the two readings of the offset differ the way ' + d.what + N' needs.'
        FROM @xo_dst AS d
        WHERE d.at_start IS NULL
        OR    d.later IS NULL
        OR    (d.smaller_at_start = 1 AND d.at_start >= d.later)
        OR    (d.smaller_at_start = 0 AND d.at_start <= d.later);

        THROW 51276, @fail_message, 1;
    END;

    IF NOT EXISTS (SELECT 1 FROM @xo_dst AS d WHERE d.winter_now <> d.smaller)
    OR NOT EXISTS (SELECT 1 FROM @xo_dst AS d WHERE d.summer_now <> d.smaller)
    BEGIN
        THROW 51279, N'case 25: the instance, not the reader: no copy of the gain at a change of offset catches a reader that takes the offset of now in the zone in northern winter, or none in northern summer, so a reader of that kind would pass in one season.', 1;
    END;

    DECLARE
        @xo_dst_i integer = 1,
        @xo_dst_n integer = (SELECT COUNT_BIG(*) FROM @xo_dst),
        @xo_dst_what nvarchar(100) = NULL,
        @xo_dst_zone sysname = NULL,
        @xo_dst_local datetime2(3) = NULL,
        @xo_dst_at_start integer = NULL,
        @xo_dst_later integer = NULL,
        @xo_dst_smaller integer = NULL,
        @xo_dst_winter integer = NULL,
        @xo_dst_summer integer = NULL,
        @xo_dst_error integer = NULL,
        @xo_dst_utc datetime2(3) = NULL;

    WHILE @xo_dst_i <= @xo_dst_n
    BEGIN
        SELECT
            @xo_dst_what = d.what,
            @xo_dst_zone = d.zone,
            @xo_dst_local = d.local_start,
            @xo_dst_at_start = d.at_start,
            @xo_dst_later = d.later,
            @xo_dst_smaller = d.smaller,
            @xo_dst_winter = d.winter_now,
            @xo_dst_summer = d.summer_now,
            @xo_dst_error = d.error_number
        FROM @xo_dst AS d
        WHERE d.id = @xo_dst_i;

        SELECT
            @xo_note =
                N'INFO case 25 (gain at ' + @xo_dst_what + N', ' + @xo_dst_zone + N' ' + CONVERT(varchar(23), @xo_dst_local, 121) +
                N'): offset at the start ' + CONVERT(varchar(11), @xo_dst_at_start) + N', an hour later ' + CONVERT(varchar(11), @xo_dst_later) +
                N', right reader ' + CONVERT(varchar(11), @xo_dst_smaller) +
                N'. A reader that takes the offset of now catches in northern winter (' + CONVERT(varchar(11), @xo_dst_winter) + N'): ' +
                CASE WHEN @xo_dst_winter <> @xo_dst_smaller THEN N'yes' ELSE N'no' END +
                N', in northern summer (' + CONVERT(varchar(11), @xo_dst_summer) + N'): ' +
                CASE WHEN @xo_dst_summer <> @xo_dst_smaller THEN N'yes' ELSE N'no' END;

        RAISERROR(N'%s', 0, 1, @xo_note) WITH NOWAIT;

        SELECT
            @xo_dst_utc = DATEADD(MINUTE, 0 - @xo_dst_smaller, @xo_dst_local);

        SELECT
            @xo_nz_sql = REPLACE(@xo_sql, N'dbo.oer_test_reader_order', N'dbo.oer_test_reader_order_dstgain');

        SELECT
            @xo_nz_sql =
                REPLACE
                (
                    @xo_nz_sql,
                    @xo_nz_t_marker,
                    N'(DATEDIFF_BIG(MILLISECOND, CONVERT(datetime2(3), N''' +
                    REPLACE(CONVERT(varchar(23), @xo_dst_utc, 121), ' ', 'T') +
                    N''', 126), SYSUTCDATETIME()) + ' + CONVERT(nvarchar(20), @xo_nz_g) + N')'
                );

        SELECT
            @xo_nz_sql =
                REPLACE
                (
                    @xo_nz_sql,
                    @xo_nz_s_marker,
                    N'CONVERT(datetime2(3), N''' +
                    REPLACE(CONVERT(varchar(23), @xo_dst_local, 121), ' ', 'T') +
                    N''', 126)'
                );

        SELECT
            @xo_nz_sql =
                REPLACE
                (
                    @xo_nz_sql,
                    @xo_nz_c_marker,
                    N'@sh_session_time = CONVERT(datetime2(3), N''' +
                    REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, CONVERT(integer, 0 - @xo_nz_g), @xo_nz_target), 121), ' ', 'T') +
                    N''', 126),'
                );

        DROP PROCEDURE IF EXISTS dbo.oer_test_reader_order_dstgain;

        EXECUTE sys.sp_executesql
            @xo_nz_sql;

        EXECUTE dbo.oer_test_reader_order_dstgain
            @since = @xo_since,
            @server_time_zone = @xo_dst_zone,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @xo_nz_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
        OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_nz_covered, @xo_nz_expected)), 2000000) > 250
        BEGIN
            SELECT
                @fail_message =
                    N'case 25: a gain read from an instance start at ' + @xo_dst_what + N' (' + @xo_dst_zone + N', ' +
                    CONVERT(varchar(11), @xo_dst_at_start) + N' minutes at ' + CONVERT(varchar(23), @xo_dst_local, 121) + N', ' +
                    CONVERT(varchar(11), @xo_dst_later) + N' minutes an hour later) did not use the smaller offset, so the start was not create_time plus the gain (create_time of the copy ' +
                    CONVERT(varchar(23), DATEADD(MILLISECOND, CONVERT(integer, 0 - @xo_nz_g), @xo_nz_target), 121) +
                    N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_nz_cur, 121), N'missing') +
                    N', gain of the copy ' + CONVERT(varchar(20), @xo_nz_g) + N' ms, @since ' + CONVERT(varchar(23), @xo_first_oldest, 121) +
                    N'; status ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                    N', covered_from expected ' + ISNULL(CONVERT(varchar(23), @xo_nz_expected, 121), N'missing') +
                    N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                    N', reason ' + ISNULL(CONVERT(nvarchar(600), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'missing') + N').';

            THROW @xo_dst_error, @fail_message, 1;
        END;

        DROP PROCEDURE dbo.oer_test_reader_order_dstgain;

        SELECT
            @xo_dst_i += 1;
    END;

    EXECUTE dbo.oer_test_reader_order_rolled
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xo_expected = REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, 7, @xo_first_oldest), 121), ' ', 'T') + '+00:00';

    /*
    A rolled run after a restart (#735, round 2). The session is stopped and started
    again, so its files hold an earlier run, and it writes 3 more files. The first
    file of the current run is the first file made at or after the restart. A window
    that starts inside it, though the file the session writes to now was made later,
    is covered from @since. A window that starts before the restart is not_collected
    from the start of that first file, not from the file written to now. The run
    before the restart ended at least 10 seconds before it, so no file of that run
    is within the drift of create_time (a known limit of the start).
    */
    WAITFOR DELAY '00:00:10';

    SELECT
        @xo_issued = CONVERT(datetime2(3), SYSUTCDATETIME()),
        @xo_loop = 0;

    ALTER EVENT SESSION oer_test_order ON SERVER STATE = STOP;
    ALTER EVENT SESSION oer_test_order ON SERVER STATE = START;

    SELECT
        @xo_cut = DATEDIFF_BIG(MILLISECOND, CONVERT(datetime2(3), N'16010101', 112), DATEADD(MILLISECOND, -50, @xo_issued)) * 10000;

    WHILE @xo_files2 < 3
    AND   @xo_loop < 20000
    BEGIN
        SELECT
            @xo_batch_end = @xo_loop + 500;

        WHILE @xo_loop < @xo_batch_end
        BEGIN
            BEGIN TRY
                THROW 51998, @xo_msg, 1;
            END TRY
            BEGIN CATCH
                SELECT
                    @xo_loop += 1;
            END CATCH;
        END;

        WAITFOR DELAY '00:00:01';

        SELECT
            @xo_files2 = COUNT_BIG(DISTINCT CASE WHEN TRY_CONVERT(bigint, REPLACE(RIGHT(f.file_name, CHARINDEX(N'_', REVERSE(f.file_name)) - 1), N'.xel', N'')) >= @xo_cut THEN f.file_name END)
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f;
    END;

    WAITFOR DELAY '00:00:04';

    SELECT TOP (1)
        @xo_run_oldest = o.oldest_utc
    FROM
    (
        SELECT
            oldest_utc = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
            made = TRY_CONVERT(bigint, REPLACE(RIGHT(f.file_name, CHARINDEX(N'_', REVERSE(f.file_name)) - 1), N'.xel', N''))
        FROM sys.fn_xe_file_target_read_file(@xo_pattern, NULL, NULL, NULL) AS f
        GROUP BY
            f.file_name
    ) AS o
    WHERE o.made >= @xo_cut
    ORDER BY
        o.made;

    IF @xo_files2 < 3
    OR @xo_run_oldest IS NULL
    BEGIN
        THROW 51258, N'case 25: the instance, not the reader: the restarted session oer_test_order did not write 3 files that hold an event, so the test has no rolled run after a restart to read.', 1;
    END;

    /* The restarted run too (#17): more files until the current one is 1 second or more after c */
    EXECUTE #oer_test_grow_current_file
        @session = N'oer_test_order',
        @cap_seconds = 60,
        @batches = @xo_batches OUTPUT;

    SELECT
        @xo_since = CONVERT(nvarchar(30), @xo_run_oldest, 126) + N'Z';

    EXECUTE dbo.oer_test_reader_order
        @since = @xo_since,
        @output = 'none',
        @result_json = @xo_r OUTPUT;

    EXECUTE #oer_test_expected_start
        @session = N'oer_test_order',
        @create_utc = @xo_create OUTPUT,
        @gain_ms = @xo_gain_ms OUTPUT,
        @c_utc = @xo_c OUTPUT,
        @file_utc = @xo_cur OUTPUT,
        @start_utc = @xo_start OUTPUT;

    SELECT
        @xo_mode =
            CASE
                WHEN @xo_start IS NULL
                OR @xo_cur IS NULL
                OR @xo_gain_ms IS NULL
                OR (@xo_c IS NOT NULL AND @xo_c > DATEADD(MILLISECOND, -250, @xo_cur))
                THEN 2
                WHEN @xo_start > DATEADD(MILLISECOND, 250, @xo_run_oldest) THEN 1
                WHEN @xo_start > DATEADD(MILLISECOND, -20, @xo_run_oldest) THEN 3 /*the band around the window: either answer (#17)*/
                ELSE 0
            END,
        @xo_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), ''), 23));

    SELECT
        @xo_note =
            N'INFO case 25 (after a restart, window at the oldest event of the first file of the run): gain ' + ISNULL(CONVERT(varchar(20), @xo_gain_ms), N'(none)') +
            N' ms, create_time ' + ISNULL(CONVERT(varchar(23), @xo_create, 121), N'(none)') +
            N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'(none)') +
            N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'(none)') +
            N', start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'(none)') +
            N', @since ' + ISNULL(CONVERT(varchar(23), @xo_run_oldest, 121), N'(none)');

    RAISERROR(N'%s', 0, 1, @xo_note) WITH NOWAIT;

    IF @xo_mode = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 25: after a restart, a window at the oldest event of the first file of the run, not checked: the start by the rule cannot be told from a start floored at the current file here (no time zone name, or c within 250 ms of that file)', 0, 1) WITH NOWAIT;
    END;

    IF (@xo_mode = 0
        AND
        (
             ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
          OR ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), '') <> REPLACE(CONVERT(varchar(23), @xo_run_oldest, 121), ' ', 'T') + '+00:00'
        ))
    OR (@xo_mode = 1
        AND
        (
             ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), '') <> 'not_collected'
          OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) > 250
        ))
    OR (@xo_mode = 3
        AND NOT
        (
            (
                 ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), '') IN ('ok', 'empty')
             AND ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), '') = REPLACE(CONVERT(varchar(23), @xo_run_oldest, 121), ' ', 'T') + '+00:00'
            )
            OR
            (
                 ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), '') = 'not_collected'
             AND ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)), 2000000) <= 250
            )
        ))
    BEGIN
        SELECT
            @fail_message =
                N'case 25: after a restart, a window that starts inside an older file of the current run did not get the answer of the rule (the start by the rule ' +
                ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing') + N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'none') + N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'none') +
                N'; status ' +
                ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' + CASE WHEN @xo_mode = 0 THEN REPLACE(CONVERT(varchar(23), @xo_run_oldest, 121), ' ', 'T') + '+00:00' WHEN @xo_mode = 3 THEN N'@since, or the start by the rule within 250 ms' ELSE N'the start by the rule' END +
                N', got ' + ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', reason ' + ISNULL(CONVERT(nvarchar(600), JSON_VALUE(@xo_r, '$.parts.deadlocks.reason')), N'missing') + N').';

        THROW 51259, @fail_message, 1;
    END;

    /* c has moved on since the call above, so the margin is made again (#17) */
    EXECUTE #oer_test_grow_current_file
        @session = N'oer_test_order',
        @cap_seconds = 60,
        @batches = @xo_batches OUTPUT;

    SELECT
        @xo_since = CONVERT(nvarchar(30), DATEADD(SECOND, -1, @xo_issued), 126) + N'Z';

    EXECUTE dbo.oer_test_reader_order
        @since = @xo_since,
        @output = 'none',
        @result_json = @xo_r OUTPUT;

    SELECT
        @xo_covered = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), ''), 23));

    /*
    The start is made at the restart: not before it was issued, and it is the start of
    the rule (#730), read here from c and the current file time and stated within 250 ms.
    The tick gain of the Windows test instance is negative (about -10.7 s there), so c is
    not read and the start is create_time. On the CI build the gain is positive (about
    0.5 s in two runs), so c is the start after the roll, seconds before the current file.
    A start floored at the current file reads seconds late and fails the check. Skipped,
    with a SKIP line, only where the two cannot be told apart (no time zone name, or c
    within 250 ms of the current file).
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_order',
        @create_utc = @xo_create OUTPUT,
        @gain_ms = @xo_gain_ms OUTPUT,
        @c_utc = @xo_c OUTPUT,
        @file_utc = @xo_cur OUTPUT,
        @start_utc = @xo_start OUTPUT;

    SELECT
        @xo_mode =
            CASE
                WHEN @xo_start IS NULL
                OR @xo_cur IS NULL
                OR @xo_gain_ms IS NULL
                OR (@xo_c IS NOT NULL AND @xo_c > DATEADD(MILLISECOND, -250, @xo_cur))
                THEN 2
                ELSE 1
            END;

    SELECT
        @xo_note =
            N'INFO case 25 (after a restart, window 1 second before it): gain ' + ISNULL(CONVERT(varchar(20), @xo_gain_ms), N'(none)') +
            N' ms, create_time ' + ISNULL(CONVERT(varchar(23), @xo_create, 121), N'(none)') +
            N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'(none)') +
            N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'(none)') +
            N', start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'(none)') +
            N', @since ' + ISNULL(CONVERT(varchar(23), DATEADD(SECOND, -1, @xo_issued), 121), N'(none)');

    RAISERROR(N'%s', 0, 1, @xo_note) WITH NOWAIT;

    IF @xo_mode = 2
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 25: after a restart, the start of the session, not checked: the start by the rule cannot be told from a start floored at the current file here (no time zone name, or c within 250 ms of that file, or the start after @since by 250 ms or less)', 0, 1) WITH NOWAIT;
    END;

    IF ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR @xo_covered IS NULL
    OR @xo_covered < DATEADD(MILLISECOND, -50, @xo_issued)
    OR (@xo_mode = 1 AND ABS(DATEDIFF_BIG(MILLISECOND, @xo_covered, @xo_start)) > 250)
    BEGIN
        SELECT
            @fail_message =
                N'case 25: after a restart, a window that starts 1 second before it was not not_collected from the start by the rule (status ' +
                ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from ' + ISNULL(JSON_VALUE(@xo_r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', start by the rule ' + ISNULL(CONVERT(varchar(23), @xo_start, 121), N'missing') +
                N', c ' + ISNULL(CONVERT(varchar(23), @xo_c, 121), N'none') +
                N', current file time ' + ISNULL(CONVERT(varchar(23), @xo_cur, 121), N'none') +
                N', restart issued ' + REPLACE(CONVERT(varchar(23), @xo_issued, 121), ' ', 'T') + '+00:00' +
                N', first event of the first file of the run ' + REPLACE(CONVERT(varchar(23), @xo_run_oldest, 121), ' ', 'T') + '+00:00' + N').';

        THROW 51269, @fail_message, 1;
    END;

    DROP PROCEDURE dbo.oer_test_reader_order;
    DROP PROCEDURE dbo.oer_test_reader_order_rolled;

    ALTER EVENT SESSION oer_test_order ON SERVER STATE = STOP;
    DROP EVENT SESSION oer_test_order ON SERVER;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> @xo_expected
    BEGIN
        SELECT
            @fail_message =
                N'case 25: after a roll between the reads, the deadlock part did not take its second oldest time from the first file made (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', covered_from expected ' + @xo_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

        THROW 51253, @fail_message, 1;
    END;

    SELECT
        @xo_note = N'PASS case 25: the oldest time of the deadlock part is the oldest event of the first file made, over ' +
        CONVERT(nvarchar(20), @xo_files) + N' files with an event (' +
        CONVERT(nvarchar(20), @xo_later_older) + N' events in later files are older than the oldest of that file)';

    RAISERROR(N'%s', 0, 1, @xo_note) WITH NOWAIT;

    /*
    Case 26 (#629): a first file that is gone when it is read by its name gives
    no row and no error, and the part reads the oldest time over every file
    instead of reporting that the files hold no event. The test makes copies
    of the installed procedure, as case 22 does, whose first-file name has a
    suffix no file has, so the read by name gives no row. The first copy
    judges coverage on that read alone, so it must still say the real oldest
    time (case 6). The second copy sees a roll between its reads and has the
    name of the second read gone, with the read over every file 7 minutes
    later, so the read after a roll is checked too.
    */
    SELECT
        @case = 26;

    DECLARE
        @xf_marker nvarchar(100) = N'@sh_first_file = f.file_name',
        @xf_fallback nvarchar(100) = N'@sh_oldest_again = MIN(CONVERT(datetime2(3), f.timestamp_utc))',
        @xf_cut integer = NULL,
        @xf_sql nvarchar(max) = NULL,
        @xf_expected varchar(40) = NULL;

    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xf_marker, N''))) / LEN(@xf_marker) <> 2
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xf_fallback, N''))) / LEN(@xf_fallback) <> 1
    BEGIN
        THROW 51254, N'case 26: the installed procedure does not read the first file name in two places and read the oldest time over every file in one fallback after a roll, so the test cannot make its copies.', 1;
    END;

    IF @xr_oldest < DATEADD(DAY, -30, SYSUTCDATETIME())
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 26: system_health on this server reaches back more than 30 days, so no valid @since starts before it', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        /* Copy 1: every read by the first file name finds no file */
        SELECT
            @xf_sql = REPLACE(STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_gone'), @xf_marker, @xf_marker + N' + N''.gone''');

        /* Copy 2: a roll is seen, only the read of the first file after it finds no file, and the read over every file is 7 minutes later */
        SELECT
            @xr_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_gone_rolled');

        SELECT
            @xr_sql = REPLACE(@xr_sql, @xr_name_marker, N'@sh_file_before = N''not the current file'';');

        SELECT
            @xr_sql = REPLACE(@xr_sql, @xf_fallback, N'@sh_oldest_again = DATEADD(MINUTE, 7, MIN(CONVERT(datetime2(3), f.timestamp_utc)))');

        SELECT
            @xf_cut = CHARINDEX(@xf_marker, @xr_sql, CHARINDEX(@xf_marker, @xr_sql) + 1);

        SELECT
            @xr_sql = STUFF(@xr_sql, @xf_cut, LEN(@xf_marker), @xf_marker + N' + N''.gone''');

        DROP PROCEDURE IF EXISTS dbo.oer_test_reader_gone;
        DROP PROCEDURE IF EXISTS dbo.oer_test_reader_gone_rolled;

        EXECUTE sys.sp_executesql
            @xf_sql;

        EXECUTE sys.sp_executesql
            @xr_sql;

        SELECT
            @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @xr_oldest), 126) + N'Z';

        EXECUTE dbo.oer_test_reader_gone
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @xf_expected = REPLACE(CONVERT(varchar(23), @xr_oldest, 121), ' ', 'T') + '+00:00';

        /* covered_from is the later of the oldest event and the start of system_health, read by the rule of the reader, as in case 6 (#123) */
        EXECUTE #oer_test_expected_start
            @session = N'system_health',
            @create_utc = @dr_create OUTPUT,
            @gain_ms = @dr_gain OUTPUT,
            @c_utc = @dr_cand OUTPUT,
            @file_utc = @dr_name_utc OUTPUT,
            @start_utc = @dr_start OUTPUT;

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
        OR NOT
        (
            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = @xf_expected
            OR
            (
                @dr_start > @xr_oldest
                AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
            )
        )
        BEGIN
            SELECT
                @fail_message =
                    N'case 26: with the first file gone when read by its name, the deadlock part did not read the oldest time over every file (status ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                    N', covered_from expected ' + @xf_expected +
                    N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

            DROP PROCEDURE dbo.oer_test_reader_gone;
            DROP PROCEDURE dbo.oer_test_reader_gone_rolled;

            THROW 51255, @fail_message, 1;
        END;

        EXECUTE dbo.oer_test_reader_gone_rolled
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @xf_expected = REPLACE(CONVERT(varchar(23), DATEADD(MINUTE, 7, @xr_oldest), 121), ' ', 'T') + '+00:00';

        DROP PROCEDURE dbo.oer_test_reader_gone;
        DROP PROCEDURE dbo.oer_test_reader_gone_rolled;

        /* the start read above still holds: when it is later than the shifted time, the start is the answer (#123) */
        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
        OR NOT
        (
            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = @xf_expected
            OR
            (
                @dr_start > DATEADD(MINUTE, 7, @xr_oldest)
                AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
            )
        )
        BEGIN
            SELECT
                @fail_message =
                    N'case 26: after a roll with the first file gone when read by its name, the deadlock part did not read the oldest time over every file (status ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                    N', covered_from expected ' + @xf_expected +
                    N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

            THROW 51256, @fail_message, 1;
        END;

        RAISERROR(N'PASS case 26: a first file that is gone when it is read by its name makes the deadlock part read the oldest time over every file, before and after a roll', 0, 1) WITH NOWAIT;
    END;

    /*
    Cases 27 and 28 (#644): the file pattern of a session, <prefix>_*.xel, also
    matches the files of another session whose file name starts with that
    prefix, such as system_health_0_x_0_<number>.xel. The test builds a
    session oer_test_own and a session oer_test_clash whose file name is the
    prefix of oer_test_own's files and 1, so its files match that pattern and
    start with a digit after the prefix, as the files of oer_test_own do: only
    the NOT LIKE half of the filter keeps them out.
    oer_test_clash starts first, so its file is the first one made, and its
    event is older than the event of oer_test_own. A copy of the installed
    procedure reads oer_test_own where the original reads system_health, and
    error_reported where it reads xml_deadlock_report and
    blocked_process_report, with @blocked_process_session = oer_test_own.
    Case 27: the deadlock part takes its oldest time and its events from the
    files of oer_test_own only. Case 28: the blocked process part counts
    only the files of oer_test_own, so the one file of a session that keeps 2
    does not read as files at their limit, and lists only its event.
    */
    SELECT
        @case = 27;

    DECLARE
        @xc_marker_bp nvarchar(100) = N'N''blocked_process_report''',
        @xc_stamp nvarchar(20) = CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())),
        @xc_own_file nvarchar(400) = NULL,
        @xc_clash_file nvarchar(400) = NULL,
        @xc_own_oldest datetime2(3) = NULL,
        @xc_clash_oldest datetime2(3) = NULL,
        @xc_own_events bigint = 0,
        @xc_clash_events bigint = 0,
        @xc_waited integer = 0,
        @xc_since datetime2(3) = NULL,
        @xc_window_start datetime2(3) = NULL,
        @xc_prefix_ok bit = 0,
        @xc_failed nvarchar(600) = N'',
        @xc_sql nvarchar(max) = NULL,
        @xc_expected varchar(40) = NULL;

    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_marker_name, N''))) / LEN(@xo_marker_name) < 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xo_marker_event, N''))) / LEN(@xo_marker_event) < 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xc_marker_bp, N''))) / LEN(@xc_marker_bp) < 1
    BEGIN
        THROW 51260, N'case 27: the installed procedure does not name system_health, xml_deadlock_report and blocked_process_report, so the test cannot make its copy.', 1;
    END;

    SET @sql = N'
CREATE EVENT SESSION
    oer_test_clash
ON SERVER
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51995
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_own_' + @xc_stamp + N'_0_1.xel'',
            max_file_size = 2,
            max_rollover_files = 2
    )
WITH
    (MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);

CREATE EVENT SESSION
    oer_test_own
ON SERVER
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51996
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_own_' + @xc_stamp + N'.xel'',
            max_file_size = 2,
            max_rollover_files = 2
    )
WITH
    (MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @sql = N'';

    ALTER EVENT SESSION oer_test_clash ON SERVER STATE = START;

    WAITFOR DELAY '00:00:01.100';

    ALTER EVENT SESSION oer_test_own ON SERVER STATE = START;

    WAITFOR DELAY '00:00:01.100';

    SELECT
        @xc_since = CONVERT(datetime2(3), SYSUTCDATETIME());

    WAITFOR DELAY '00:00:01.100';

    BEGIN TRY
        THROW 51995, N'oer test: an event of oer_test_clash', 1;
    END TRY
    BEGIN CATCH
        SELECT
            @xc_waited = 0;
    END CATCH;

    WAITFOR DELAY '00:00:01.100';

    BEGIN TRY
        THROW 51996, N'oer test: an event of oer_test_own', 1;
    END TRY
    BEGIN CATCH
        SELECT
            @xc_waited = 0;
    END CATCH;

    SELECT
        @xc_own_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_own'
    AND   t.target_name = N'event_file';

    SELECT
        @xc_clash_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_clash'
    AND   t.target_name = N'event_file';

    /* Each session writes its event within its 1 second dispatch latency */
    WHILE @xc_waited < 10
    AND  (@xc_own_events < 1 OR @xc_clash_events < 1)
    BEGIN
        WAITFOR DELAY '00:00:01';

        SELECT
            @xc_waited += 1;

        SELECT
            @xc_own_events = COUNT_BIG(*),
            @xc_own_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
        FROM sys.fn_xe_file_target_read_file(@xc_own_file, NULL, NULL, NULL) AS f;

        SELECT
            @xc_clash_events = COUNT_BIG(*),
            @xc_clash_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
        FROM sys.fn_xe_file_target_read_file(@xc_clash_file, NULL, NULL, NULL) AS f;
    END;

    /*
    #732: this check failed once in CI and its message named no condition, so it
    now says which of the four failed and what the instance wrote.
    The check no longer asks whether the event of oer_test_clash is later than
    the reading of the clock taken 1.1 seconds before it was raised. An event
    carries the time of the Extended Events clock, and that clock can stand
    hundreds of milliseconds from the clock of the session in a CI container:
    the first event of a new system_health reads before its create_time there
    (#722). The reading left only 1.1 seconds of room for that offset. Which
    condition failed in CI is not known: on a lab instance (SQL Server 2025 on
    Windows) 25 runs of this setup passed all five conditions, the two clocks
    stood within 15 milliseconds, and the files were read complete at the first
    poll every time, so the failure did not show there. The INFO line below
    prints the offset on every run. The reader compares @since with the times
    in the files, so the window start below comes from the file of
    oer_test_clash, not from the clock: it is 1 second before that event on
    any offset, and the order of the two events is read from the files alone.
    */
    SELECT
        @xc_prefix_ok =
            CASE
                WHEN LEFT(@xc_clash_file, LEN(@xc_own_file) - CHARINDEX(N'_', REVERSE(@xc_own_file)) + 1) = LEFT(@xc_own_file, LEN(@xc_own_file) - CHARINDEX(N'_', REVERSE(@xc_own_file))) + N'_'
                THEN 1
                ELSE 0
            END;

    IF @xc_own_events <> 1
    OR @xc_clash_events <> 1
    OR @xc_clash_oldest >= @xc_own_oldest
    OR @xc_prefix_ok = 0
    BEGIN
        SELECT
            @xc_failed =
                CASE WHEN @xc_own_events <> 1 THEN N' oer_test_own did not write exactly one event.' ELSE N'' END +
                CASE WHEN @xc_clash_events <> 1 THEN N' oer_test_clash did not write exactly one event.' ELSE N'' END +
                CASE WHEN @xc_clash_oldest >= @xc_own_oldest THEN N' The event of oer_test_clash is not before the event of oer_test_own.' ELSE N'' END +
                CASE WHEN @xc_prefix_ok = 0 THEN N' The file of oer_test_clash does not share the prefix of the file of oer_test_own.' ELSE N'' END;

        SELECT
            @fail_message =
                N'case 27: the instance, not the reader: oer_test_own and oer_test_clash did not each write one event, the event of oer_test_clash first, into files that share the prefix of oer_test_own.' +
                @xc_failed +
                N' Seen after ' + CONVERT(nvarchar(11), @xc_waited) + N' wait(s): oer_test_own events ' + CONVERT(nvarchar(20), @xc_own_events) +
                N', oer_test_clash events ' + CONVERT(nvarchar(20), @xc_clash_events) +
                N', oer_test_own oldest ' + ISNULL(CONVERT(nvarchar(23), @xc_own_oldest, 121), N'none') +
                N', oer_test_clash oldest ' + ISNULL(CONVERT(nvarchar(23), @xc_clash_oldest, 121), N'none') +
                N', clock reading taken 1.1 seconds before the first event ' + ISNULL(CONVERT(nvarchar(23), @xc_since, 121), N'none') +
                N', oer_test_own file ' + ISNULL(LEFT(@xc_own_file, 300), N'none') +
                N', oer_test_clash file ' + ISNULL(LEFT(@xc_clash_file, 300), N'none') + N'.';

        THROW 51261, @fail_message, 1;
    END;

    SELECT
        @xc_window_start = DATEADD(MILLISECOND, -1000, @xc_clash_oldest);

    /* The offset of the two clocks, so a CI log shows it on a passing run: about 1100 where they agree */
    SELECT
        @fail_message = N'INFO case 27: the event of oer_test_clash is ' + CONVERT(nvarchar(11), DATEDIFF(MILLISECOND, @xc_since, @xc_clash_oldest)) + N' ms after the clock reading taken 1.1 seconds before it was raised (about 1100 where the clocks agree)';

    RAISERROR(@fail_message, 0, 1) WITH NOWAIT;

    SELECT
        @fail_message = NULL;

    SELECT
        @xc_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_clash');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xo_marker_name, N'N''oer_test_own''');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xo_marker_event, N'N''error_reported''');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xc_marker_bp, N'N''error_reported''');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_clash;

    EXECUTE sys.sp_executesql
        @xc_sql;

    EXECUTE sys.sp_configure
        N'blocked process threshold (s)',
        5;

    RECONFIGURE;

    SELECT
        @s = CONVERT(nvarchar(30), @xc_window_start, 126) + N'Z';

    EXECUTE dbo.oer_test_reader_clash
        @since = @s,
        @blocked_process_session = N'oer_test_own',
        @output = 'none',
        @result_json = @r OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_clash;

    SELECT
        @xc_expected = REPLACE(CONVERT(varchar(23), @xc_own_oldest, 121), ' ', 'T') + '+00:00';

    /*
    covered_from is the later of the oldest event of the own session and the start of that session
    (#123): the event of the other session is before both, so it still cannot be the answer. The start
    is read by the rule of the reader and accepted within 1 second, as in case 6.
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_own',
        @create_utc = @dr_create OUTPUT,
        @gain_ms = @dr_gain OUTPUT,
        @c_utc = @dr_cand OUTPUT,
        @file_utc = @dr_name_utc OUTPUT,
        @start_utc = @dr_start OUTPUT;

    IF NOT
    (
        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = @xc_expected
        OR
        (
            @dr_start > @xc_own_oldest
            AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
        )
    )
    BEGIN
        SELECT
            @fail_message =
                N'case 27: the deadlock part did not take its oldest time from the files of its own session (covered_from expected ' + @xc_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') +
                N', the event of the other session is at ' + REPLACE(CONVERT(varchar(23), @xc_clash_oldest, 121), ' ', 'T') + '+00:00' + N').';

        THROW 51262, @fail_message, 1;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.events_found'), '') <> '1'
    BEGIN
        SELECT
            @fail_message =
                N'case 27: the deadlock part did not list only the event of its own session (events_found ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.events_found'), N'missing') + N', expected 1).';

        THROW 51263, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 27: the deadlock part reads its oldest time and its events from the files of its own session only, not from another session whose file name starts with its prefix', 0, 1) WITH NOWAIT;

    SELECT
        @case = 28;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'), '') <> '1'
    BEGIN
        SELECT
            @fail_message =
                N'case 28: the blocked process part did not list only the event of its own session (events_found ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'), N'missing') + N', expected 1).';

        THROW 51264, @fail_message, 1;
    END;

    /*
    oer_test_own filters its event, so the part is not_collected for that
    filter on main and on the head alike. Files at their limit add their own
    sentence to the reason, and the one file of oer_test_own, which keeps 2,
    is not at its limit.
    */
    IF CHARINDEX(N' file(s) hold events, and the oldest kept event is from ', ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), N'')) > 0
    OR JSON_VALUE(@r, '$.parts.blocked_process_reports.reason') IS NULL
    BEGIN
        SELECT
            @fail_message =
                N'case 28: the blocked process part counted the file of another session as its own, so its one file read as files at their limit (reason ' +
                ISNULL(LEFT(JSON_VALUE(@r, '$.parts.blocked_process_reports.reason'), 300), N'missing') + N').';

        THROW 51265, @fail_message, 1;
    END;

    ALTER EVENT SESSION oer_test_clash ON SERVER STATE = STOP;

    ALTER EVENT SESSION oer_test_own ON SERVER STATE = STOP;

    DROP EVENT SESSION oer_test_clash ON SERVER;

    DROP EVENT SESSION oer_test_own ON SERVER;

    RAISERROR(N'PASS case 28: the blocked process part counts and reads the files of its own session only, not those of another session whose file name starts with its prefix', 0, 1) WITH NOWAIT;

    /*
    Case 29 (#644): SQL Server keeps the case of the extension a session
    names, so a session with a file name that ends in .XEL writes
    <name>_0_<number>.XEL. Under a case-sensitive server collation,
    f.file_name LIKE N'%.xel' is false for those files. A copy of the
    installed procedure reads oer_test_upper, whose file name ends in .XEL,
    for both parts, and each part lists its one event. Under a
    case-insensitive server collation the case passes with either filter.
    */
    SELECT
        @case = 29;

    SELECT
        @xc_own_file = NULL,
        @xc_own_events = 0,
        @xc_waited = 0;

    SET @sql = N'
CREATE EVENT SESSION
    oer_test_upper
ON SERVER
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51997
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_upper_' + @xc_stamp + N'.XEL'',
            max_file_size = 2,
            max_rollover_files = 2
    )
WITH
    (MAX_DISPATCH_LATENCY = 1 SECONDS, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @sql = N'';

    ALTER EVENT SESSION oer_test_upper ON SERVER STATE = START;

    WAITFOR DELAY '00:00:01.100';

    SELECT
        @xc_since = CONVERT(datetime2(3), SYSUTCDATETIME());

    WAITFOR DELAY '00:00:01.100';

    BEGIN TRY
        THROW 51997, N'oer test: an event of oer_test_upper', 1;
    END TRY
    BEGIN CATCH
        SELECT
            @xc_waited = 0;
    END CATCH;

    SELECT
        @xc_own_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_upper'
    AND   t.target_name = N'event_file';

    /* The session writes its event within its 1 second dispatch latency */
    WHILE @xc_waited < 10
    AND   @xc_own_events < 1
    BEGIN
        WAITFOR DELAY '00:00:01';

        SELECT
            @xc_waited += 1;

        SELECT
            @xc_own_events = COUNT_BIG(*)
        FROM sys.fn_xe_file_target_read_file(@xc_own_file, NULL, NULL, NULL) AS f;
    END;

    IF @xc_own_events <> 1
    OR RIGHT(@xc_own_file, 4) COLLATE Latin1_General_100_BIN2 <> N'.XEL'
    BEGIN
        THROW 51266, N'case 29: the instance, not the reader: oer_test_upper did not write one event into a file whose name ends in .XEL.', 1;
    END;

    /* plant_defects.py reads this line: on such a server a literal .xel cannot be told from the extension of the file */
    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.fn_xe_file_target_read_file(@xc_own_file, NULL, NULL, NULL) AS f
        WHERE f.file_name LIKE N'%.xel'
    )
    BEGIN
        RAISERROR(N'NOTE this server compares f.file_name without case, so a literal .xel also matches .XEL and plants 64 and 65 are not applicable', 0, 1) WITH NOWAIT;
    END;

    SELECT
        @xc_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_clash');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xo_marker_name, N'N''oer_test_upper''');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xo_marker_event, N'N''error_reported''');

    SELECT
        @xc_sql = REPLACE(@xc_sql, @xc_marker_bp, N'N''error_reported''');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_clash;

    EXECUTE sys.sp_executesql
        @xc_sql;

    SELECT
        @s = CONVERT(nvarchar(30), @xc_since, 126) + N'Z';

    EXECUTE dbo.oer_test_reader_clash
        @since = @s,
        @blocked_process_session = N'oer_test_upper',
        @output = 'none',
        @result_json = @r OUTPUT;

    DROP PROCEDURE dbo.oer_test_reader_clash;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.events_found'), '') <> '1'
    BEGIN
        SELECT
            @fail_message =
                N'case 29: the deadlock part did not read the files of a session whose file name ends in .XEL (events_found ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.events_found'), N'missing') +
                N', status ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') + N', expected 1 event).';

        THROW 51267, @fail_message, 1;
    END;

    IF ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'), '') <> '1'
    BEGIN
        SELECT
            @fail_message =
                N'case 29: the blocked process part did not read the files of a session whose file name ends in .XEL (events_found ' +
                ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.events_found'), N'missing') +
                N', status ' + ISNULL(JSON_VALUE(@r, '$.parts.blocked_process_reports.status'), N'missing') + N', expected 1 event).';

        THROW 51268, @fail_message, 1;
    END;

    ALTER EVENT SESSION oer_test_upper ON SERVER STATE = STOP;

    DROP EVENT SESSION oer_test_upper ON SERVER;

    RAISERROR(N'PASS case 29: both parts read the files of a session whose file name ends in .XEL, whatever the case-sensitivity of the server collation', 0, 1) WITH NOWAIT;

    /*
    Case 30 (#729): the outcome row of a run may start up to 2 seconds after
    the first step of its run. Agent wrote such a row in a run of two steps that
    both failed, with a lock held on msdb.dbo.sysjobhistory while they ran: the
    first step started 1 second before the second step and the outcome row. The
    test writes that history, the shape found on a test instance, at times
    arithmetic on SYSDATETIME() as case 14 does (local time, so the case is
    unsafe in the 95 minutes after an autumn change of the instance's clock,
    like case 14): step 1 for 1 second, step 2 from 1 second later for 3
    seconds, the outcome row, failed, from that same second for 10 seconds.
    Both steps must read failed. Without the slack, step 1 reads no_outcome,
    since the outcome row starts after it.
    */
    SELECT
        @case = 30;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-written-slack',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @slack_job OUTPUT;

    SELECT
        @local_now = SYSDATETIME();

    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = @slack_job,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = 0,
        run_date = CONVERT(integer, CONVERT(char(8), v.start_local, 112)),
        run_time = DATEPART(HOUR, v.start_local) * 10000 + DATEPART(MINUTE, v.start_local) * 100 + DATEPART(SECOND, v.start_local),
        run_duration = v.run_duration,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, 1, N'step one', DATEADD(MINUTE, -10, @local_now), 1),
            (2, 2, N'step two', DATEADD(SECOND, -599, @local_now), 3),
            (3, 0, N'(Job outcome)', DATEADD(SECOND, -599, @local_now), 10)
    ) AS v (n, step_id, step_name, start_local, run_duration)
    ORDER BY
        v.n;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -11, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @count = COUNT_BIG(*),
        @json_rows = SUM(CASE WHEN e.job_outcome = 'failed' THEN 1 ELSE 0 END)
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        job_outcome varchar(20) '$.job_outcome'
    ) AS e
    WHERE e.kind = 'step_failed'
    AND   e.job_name = N'oer-test-written-slack';

    IF ISNULL(@count, 0) <> 2
    OR ISNULL(@json_rows, 0) <> 2
    BEGIN
        SELECT
            @fail_message =
                N'case 30: a run of two failed steps whose outcome row starts 1 second after its first step did not give both steps the outcome failed (step_failed events ' +
                CONVERT(nvarchar(20), ISNULL(@count, 0)) + N', with outcome failed ' + CONVERT(nvarchar(20), ISNULL(@json_rows, 0)) + N', expected 2 and 2).';

        THROW 51270, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 30: an outcome row that starts 1 second after the first step of its run is that step''s outcome', 0, 1) WITH NOWAIT;

    /*
    Case 31 (#4, #11): the oldest time of a session with one memory partition
    is read from the first 1000 rows of its first file, and it is the oldest
    event of the file. The session oer_test_none has one partition and writes
    1500 events to one file, so the first 1000 rows are not the whole file. The
    read is checked on the value, which the cut of the read must not change.
    The value cannot tell the read of 1000 rows from a read of the whole file
    (the first row is the oldest in both), so two copies of the reader count
    the rows each read touches and add the count in milliseconds to the time
    it reads (the first read, and the second read after a roll of the files).
    A copy then states a covered_from of the oldest event plus 1000 ms for
    the first read and plus 2000 ms for the second, only when that read is the
    one of the first 1000 rows: a whole-file read, a read of another row
    count, or a branch not taken for a one-partition session gives another
    time (#4).
    The call cost cannot be told from this case: a file of 1500 events costs
    less than the fixed cost of a call.

    #11: whether a pushed timestamp_utc bound filters differs between builds (it
    is ignored on the SQL Server 2022 and 2019 builds measured). The case has two
    parts, and they prove different things.
    First, a copy that counts the rows of the filtered read of a session of more
    than one partition (the read where the bound runs): the one-partition session of
    this case is read as a PER_CPU one by the copy, and the expected time is the
    oldest event plus the rows the build keeps at or before the first row. It runs on
    every build, and it fails on a bound turned to >= (plant P3) where >= keeps a
    different count than <= does, as it does on the 2022 build measured (>= keeps none).
    It cannot catch the bound taken out (plant P11out) where the build ignores the
    bound, because the read keeps every row with it and without it, and it cannot catch
    P3 on a build that ignores both <= and >=. Only a build where the bound filters
    catches P11out.
    Second, a probe of the bound on the same file: a bound 100 ns below the oldest
    event must give zero rows, and a bound at the oldest event at least one. Only
    then does it check that the filtered read keeps the oldest event. Where the
    probe shows the bound is ignored, the case prints a SKIP line for that part and
    counts it as skipped: it never passes there. That part reads the file in this
    test, not the procedure, so it cannot catch a change to the procedure by itself.
    */
    SELECT
        @case = 31;

    DECLARE
        @xn_sql nvarchar(max) = NULL,
        @xn_file nvarchar(400) = NULL,
        @xn_pattern nvarchar(400) = NULL,
        @xn_msg nvarchar(2000) = REPLICATE(CONVERT(nvarchar(max), N'oer test: this error fills the file of oer_test_none. '), 4),
        @xn_loop integer = 0,
        @xn_events bigint = 0,
        @xn_prior bigint = -1,
        @xn_waited integer = 0,
        @xn_oldest7 datetime2(7) = NULL,
        @xn_oldest datetime2(3) = NULL,
        @xn_below bigint = NULL,
        @xn_at bigint = NULL,
        @xn_filtered7 datetime2(7) = NULL,
        @xn_expected varchar(40) = NULL,
        @xn_first_marker nvarchar(100) = N'@sh_oldest = CONVERT(datetime2(3), MIN(p.timestamp_utc))',
        @xn_again_marker nvarchar(100) = N'@sh_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))',
        @xn_name_marker nvarchar(100) = N'@sh_file_before = @sh_file;',
        @xn_part_marker nvarchar(100) = N'm.memory_partition_mode_desc = N''NONE''',
        @xn_filter_marker nvarchar(100) = N'@sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))',
        @xn_pos integer = NULL,
        @xn_first7 datetime2(7) = NULL,
        @xn_kept bigint = NULL,
        @xn_count_sql nvarchar(max) = NULL;

    SET @xn_sql = N'
CREATE EVENT SESSION
    oer_test_none
ON SERVER
    ADD EVENT sqlserver.error_reported
    (
        WHERE error_number = 51997
    )
    ADD TARGET package0.event_file
    (
        SET filename = N''oer_test_none_' + CONVERT(nvarchar(20), DATEDIFF(SECOND, '20260101', SYSUTCDATETIME())) + N'.xel'',
            max_file_size = 8,
            max_rollover_files = 5
    )
WITH
    (MAX_MEMORY = 4096 KB, MAX_DISPATCH_LATENCY = 1 SECONDS, MEMORY_PARTITION_MODE = NONE, STARTUP_STATE = OFF);';

    EXECUTE sys.sp_executesql
        @xn_sql;

    ALTER EVENT SESSION oer_test_none ON SERVER STATE = START;

    SELECT
        @xn_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'oer_test_none'
    AND   t.target_name = N'event_file';

    SELECT
        @xn_pattern = LEFT(@xn_file, LEN(@xn_file) - CHARINDEX(N'_', REVERSE(@xn_file))) + N'_*.xel';

    WHILE @xn_loop < 1500
    BEGIN
        BEGIN TRY
            THROW 51997, @xn_msg, 1;
        END TRY
        BEGIN CATCH
            SELECT
                @xn_loop += 1;
        END CATCH;
    END;

    /* The file is read when two reads 2 seconds apart agree, so that no late flush moves a count */
    WHILE @xn_waited < 10
    AND   @xn_events <> @xn_prior
    BEGIN
        SELECT
            @xn_prior = @xn_events,
            @xn_waited += 1;

        WAITFOR DELAY '00:00:02';

        SELECT
            @xn_events = COUNT_BIG(*)
        FROM sys.fn_xe_file_target_read_file(@xn_pattern, NULL, NULL, NULL) AS f;
    END;

    IF @xn_events <> @xn_prior
    OR @xn_events < 1100
    BEGIN
        THROW 51280, N'case 31: the instance, not the reader: the session oer_test_none did not settle on more than 1000 events in its file.', 1;
    END;

    SELECT
        @xn_oldest7 = MIN(f.timestamp_utc),
        @xn_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@xn_pattern, NULL, NULL, NULL) AS f;

    /* The reader, as a copy that reads this session where the original reads system_health and error_reported where it reads xml_deadlock_report */
    SELECT
        @xn_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_none');

    SELECT
        @xn_sql = REPLACE(@xn_sql, N'N''system_health''', N'N''oer_test_none''');

    SELECT
        @xn_sql = REPLACE(@xn_sql, N'N''xml_deadlock_report''', N'N''error_reported''');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none;

    EXECUTE sys.sp_executesql
        @xn_sql;

    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(MINUTE, -1, @xn_oldest), 126) + N'Z';

    EXECUTE dbo.oer_test_reader_none
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xn_expected = REPLACE(CONVERT(varchar(23), @xn_oldest, 121), ' ', 'T') + '+00:00';

    /*
    covered_from is the later of the oldest event and the start of the session (#123). The session
    writes its 1500 events as soon as it starts, so its start by the rule of the reader (create_time
    plus the gain of the tick count) can read later than its oldest event. The start is read here
    by that rule, once, for this check and the filtered read below (the checks with a shift of 1000
    ms or 2000 ms are later than the start), and accepted within 1 second.
    */
    EXECUTE #oer_test_expected_start
        @session = N'oer_test_none',
        @create_utc = @dr_create OUTPUT,
        @gain_ms = @dr_gain OUTPUT,
        @c_utc = @dr_cand OUTPUT,
        @file_utc = @dr_name_utc OUTPUT,
        @start_utc = @dr_start OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR NOT
    (
        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = @xn_expected
        OR
        (
            @dr_start > @xn_oldest
            AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
        )
    )
    BEGIN
        SELECT
            @fail_message =
                N'case 31: the deadlock part did not take the oldest event of a one-partition session of ' +
                CONVERT(nvarchar(20), @xn_events) +
                N' events as its covered_from (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', expected ' + @xn_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

        THROW 51281, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 31 (#4): the oldest time of a one-partition session of %I64d events is the oldest event of its file', 0, 1, @xn_events) WITH NOWAIT;

    /*
    #4: the rows each read touches (see the header of this case). The same copy
    of the reader, with the count of the rows of the read added to the time it
    reads, in milliseconds: COUNT_BIG(*) over the first 1000 rows of the file is
    1000 for a file of more than 1000 events. The copy for the first read states
    the oldest event plus 1000 ms. The copy for the second read is made to take
    the roll branch (the file name noted before the reads is not the current
    one) and adds twice the count, so that the later of its two reads, which the
    reader states, is the second read: the oldest event plus 2000 ms. Read in
    one copy, the first read would hide a second read of fewer rows, as the
    later of the two wins.
    */
    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xn_first_marker, N''))) / LEN(@xn_first_marker) <> 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xn_again_marker, N''))) / LEN(@xn_again_marker) <> 3
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xn_name_marker, N''))) / LEN(@xn_name_marker) <> 1
    BEGIN
        THROW 51283, N'case 31: the installed procedure has no single read of the oldest time over the first rows of the first file (alias p), not exactly three second reads of it after a roll, or no single place that notes the file name before the reads, so the test cannot count the rows each read touches.', 1;
    END;

    SELECT
        @xn_count_sql = REPLACE(@xn_sql, N'dbo.oer_test_reader_none', N'dbo.oer_test_reader_none_first');

    SELECT
        @xn_count_sql = REPLACE(@xn_count_sql, @xn_first_marker, N'@sh_oldest = CONVERT(datetime2(3), DATEADD(MILLISECOND, CONVERT(integer, COUNT_BIG(*)), MIN(p.timestamp_utc)))');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_first;

    EXECUTE sys.sp_executesql
        @xn_count_sql;

    EXECUTE dbo.oer_test_reader_none_first
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xn_expected = REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, 1000, @xn_oldest), 121), ' ', 'T') + '+00:00';

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> @xn_expected
    BEGIN
        SELECT
            @fail_message =
                N'case 31: the first read of the oldest time of a one-partition session of ' +
                CONVERT(nvarchar(20), @xn_events) +
                N' events did not touch 1000 rows (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', expected covered_from ' + @xn_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

        THROW 51284, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 31 (#4): the first read of the oldest time of a one-partition session reads its first 1000 rows', 0, 1) WITH NOWAIT;

    SELECT
        @xn_count_sql = REPLACE(@xn_sql, N'dbo.oer_test_reader_none', N'dbo.oer_test_reader_none_roll');

    SELECT
        @xn_count_sql = REPLACE(@xn_count_sql, @xn_name_marker, N'@sh_file_before = N''not the current file'';');

    SELECT
        @xn_count_sql = REPLACE(@xn_count_sql, @xn_again_marker, N'@sh_oldest_again = CONVERT(datetime2(3), DATEADD(MILLISECOND, 2 * CONVERT(integer, COUNT_BIG(*)), MIN(f.timestamp_utc)))');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_roll;

    EXECUTE sys.sp_executesql
        @xn_count_sql;

    EXECUTE dbo.oer_test_reader_none_roll
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xn_expected = REPLACE(CONVERT(varchar(23), DATEADD(MILLISECOND, 2000, @xn_oldest), 121), ' ', 'T') + '+00:00';

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> @xn_expected
    BEGIN
        SELECT
            @fail_message =
                N'case 31: the second read of the oldest time after a roll of the files, for a one-partition session of ' +
                CONVERT(nvarchar(20), @xn_events) +
                N' events, did not touch 1000 rows (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', expected covered_from ' + @xn_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

        THROW 51285, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 31 (#4): the second read of the oldest time after a roll, for a one-partition session, reads its first 1000 rows', 0, 1) WITH NOWAIT;

    /*
    #11, the read the procedure makes for a session of more than one partition: the
    first row of the file, then the minimum over the rows at or before that time. A copy
    reads this session as one of more than one partition (the catalog test names PER_CPU
    in place of NONE) and adds the count of the rows of that filtered read to the time it
    reads, in milliseconds. The count is what the build gives for the bound, so the
    expected time is the oldest event plus the count of the rows at or before the first row
    of the file, read here with the same bound: all rows where the build ignores the bound,
    the few at the first row where it filters. A bound turned to >= keeps another count or
    none, and then the fallback reads the whole file with no count, so its time has no count
    added (plant P3 of the review of PR 111). It cannot tell a bound taken out from the
    bound where the build ignores it (both read every row), and it cannot tell P3 from the
    right bound on a build where the bound is ignored for both <= and >=.
    */
    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xn_part_marker, N''))) / LEN(@xn_part_marker) <> 1
    OR (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xn_filter_marker, N''))) / LEN(@xn_filter_marker) <> 2
    BEGIN
        THROW 51286, N'case 31: the installed procedure has no single catalog test for one partition, or not exactly two reads of the minimum time over rows at or before the first row (the filtered read, then the whole-file read), so the test cannot count the rows of the filtered read.', 1;
    END;

    SELECT
        @xn_count_sql = REPLACE(@xn_sql, N'dbo.oer_test_reader_none', N'dbo.oer_test_reader_none_multi');

    SELECT
        @xn_count_sql = REPLACE(@xn_count_sql, @xn_part_marker, N'm.memory_partition_mode_desc = N''PER_CPU''');

    SELECT
        @xn_pos = CHARINDEX(@xn_filter_marker, @xn_count_sql);

    SELECT
        @xn_count_sql = STUFF(@xn_count_sql, @xn_pos, LEN(@xn_filter_marker), N'@sh_oldest = CONVERT(datetime2(3), DATEADD(MILLISECOND, CONVERT(integer, COUNT_BIG(*)), MIN(f.timestamp_utc)))');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_none_multi;

    EXECUTE sys.sp_executesql
        @xn_count_sql;

    EXECUTE dbo.oer_test_reader_none_multi
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT TOP (1)
        @xn_first7 = f.timestamp_utc
    FROM sys.fn_xe_file_target_read_file(@xn_file, NULL, NULL, NULL) AS f;

    SELECT
        @xn_kept = COUNT_BIG(*)
    FROM sys.fn_xe_file_target_read_file(@xn_file, NULL, NULL, NULL) AS f
    WHERE f.timestamp_utc <= @xn_first7;

    SELECT
        @xn_expected = REPLACE(CONVERT(varchar(23), CONVERT(datetime2(3), DATEADD(MILLISECOND, CONVERT(integer, @xn_kept), @xn_oldest7)), 121), ' ', 'T') + '+00:00';

    /* The later of that time and the start of the session read at the first check of this case (#123), the start within 1 second */
    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR NOT
    (
        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') = @xn_expected
        OR
        (
            @dr_start > CONVERT(datetime2(3), DATEADD(MILLISECOND, CONVERT(integer, @xn_kept), @xn_oldest7))
            AND ABS(DATEDIFF_BIG(MILLISECOND, TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23), 126), @dr_start)) <= 1000
        )
    )
    BEGIN
        SELECT
            @fail_message =
                N'case 31: the filtered read of the oldest time of a session of more than one partition did not touch the rows at or before the first row of the file (status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'missing') +
                N', rows ' + CONVERT(nvarchar(20), @xn_kept) +
                N', expected covered_from ' + @xn_expected +
                N', got ' + ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'missing') + N').';

        THROW 51287, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 31 (#11): the read of the oldest time for a session of more than one partition reads the %I64d rows at or before the first row of the file', 0, 1, @xn_kept) WITH NOWAIT;

    /* #11: does a pushed timestamp_utc bound filter on this build? */
    SELECT
        @xn_below = COUNT_BIG(*)
    FROM sys.fn_xe_file_target_read_file(@xn_file, NULL, NULL, NULL) AS f
    WHERE f.timestamp_utc <= DATEADD(NANOSECOND, -100, @xn_oldest7);

    SELECT
        @xn_at = COUNT_BIG(*)
    FROM sys.fn_xe_file_target_read_file(@xn_file, NULL, NULL, NULL) AS f
    WHERE f.timestamp_utc <= @xn_oldest7;

    IF ISNULL(@xn_below, -1) <> 0
    OR ISNULL(@xn_at, 0) < 1
    BEGIN
        SELECT
            @skipped += 1;

        RAISERROR(N'SKIP case 31 (#11): the pushed timestamp_utc filter was not checked: on this build a bound 100 ns below the oldest event gives %I64d rows and a bound at it gives %I64d, so the bound is ignored or reads wrong, and no filtered read is judged here', 0, 1, @xn_below, @xn_at) WITH NOWAIT;

        /* The line plant_defects.py reads (plant 82): on this build the bound taken out reads what the bound reads */
        RAISERROR(N'NOTE case 31 (#11): this build ignores or misreads a pushed timestamp_utc bound, so a read with the bound taken out cannot be told from the read with it', 0, 1) WITH NOWAIT;
    END;
    ELSE
    BEGIN
        SELECT
            @xn_filtered7 = MIN(f.timestamp_utc)
        FROM sys.fn_xe_file_target_read_file(@xn_file, NULL, NULL, NULL) AS f
        WHERE f.timestamp_utc <= @xn_oldest7;

        IF @xn_filtered7 IS NULL
        OR @xn_filtered7 <> @xn_oldest7
        BEGIN
            SELECT
                @fail_message =
                    N'case 31: on a build where the pushed timestamp_utc bound filters, the read filtered at or before the oldest event did not keep it (got ' +
                    ISNULL(CONVERT(varchar(30), @xn_filtered7, 121), N'no row') +
                    N', expected ' + CONVERT(varchar(30), @xn_oldest7, 121) + N').';

            THROW 51282, @fail_message, 1;
        END;

        RAISERROR(N'PASS case 31 (#11): the pushed timestamp_utc bound filters on this build, and the filtered read keeps the oldest event', 0, 1) WITH NOWAIT;
    END;

    /*
    Case 32 (#4): the job history read keeps only the rows that can reach the
    window and the oldest row of each job, and the output is what it was when
    it kept every row. The test writes the history of two jobs itself, in the
    order of instance_id that an out-of-order history has: the oldest rows of a
    job (two of them, at the same second) are written last, with the highest
    instance_id. Times are labels: an old row is placed from @since as it is, the
    way the read tests it (its raw local end against @since less 26 hours), so
    that the case does not depend on the clock of the server.
    Job oer-test-order-k: three old rows that the window cannot reach (60, 40
    and 28 hours before @since), a failed step with its failed outcome row one
    second after @since, and the two oldest rows (100 hours before @since).
    The job is made before @since, so it is checked for coverage: without its
    oldest row it would keep no row from before @since and the jobs part would
    name it as a job whose history was trimmed.
    Job oer-test-order-n: its failed step and outcome row are at one second
    after @since in a zone 12 hours behind UTC (Dateline Standard Time), so
    their raw local time is 12 hours before @since, and a window that read
    only an hour back would lose them. Its oldest row is 50 hours back.
    Three checks, in this order, each one the output of the installed
    procedure against the output as it was before the read kept fewer rows
    (the values below were taken from the read without the filter), then the
    rows the read keeps, counted by a copy of the reader that writes the rows
    of #job_history of the two jobs to a table just after the insert:
    1. the events of job k and its coverage;
    2. the events of job n with the zone 12 hours behind UTC;
    3. the rows kept: the failed step and outcome rows of both jobs, the two
       oldest rows of k and the oldest row of n, and none of the others.
    A history in which a row with a later instance_id than a window row is
    older than the window by more than 26 hours has a different chain than it
    had (that row is no longer in the table), and the test does not cover it.
    */
    SELECT
        @case = 32;

    DECLARE
        @xh_job_k uniqueidentifier = NULL,
        @xh_job_n uniqueidentifier = NULL,
        @xh_since datetime2(3) = NULL,
        @xh_base datetime2(0) = NULL,
        @xh_u datetime2(0) = NULL,
        @xh_u_local datetime2(0) = NULL,
        @xh_u_zone datetime2(0) = NULL,
        @xh_marker nvarchar(200) = N'msdb times are server local time: convert them to UTC here, and only here,',
        @xh_sql nvarchar(max) = NULL,
        @xh_got nvarchar(max) = NULL,
        @xh_expected nvarchar(max) = NULL;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-order-k',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @xh_job_k OUTPUT;

    EXECUTE msdb.dbo.sp_add_job
        @job_name = N'oer-test-order-n',
        @description = N'overnight-events-reader test: history written by test.sql',
        @job_id = @xh_job_n OUTPUT;

    /* @since is after the jobs were made, so they count as existing before it */
    WAITFOR DELAY '00:00:05';

    SELECT
        @xh_since = DATEADD(SECOND, -3, SYSUTCDATETIME());

    SELECT
        @xh_base = CONVERT(datetime2(0), @xh_since);

    SELECT
        @xh_u = DATEADD(SECOND, 1, @xh_base);

    SELECT
        @xh_u_local = DATEADD(MINUTE, DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), @xh_u),
        @xh_u_zone = DATEADD(HOUR, -12, @xh_u);

    INSERT INTO
        msdb.dbo.sysjobhistory
    (
        job_id,
        step_id,
        step_name,
        sql_message_id,
        sql_severity,
        message,
        run_status,
        run_date,
        run_time,
        run_duration,
        operator_id_emailed,
        operator_id_netsent,
        operator_id_paged,
        retries_attempted,
        server
    )
    SELECT
        job_id = v.job_id,
        step_id = v.step_id,
        step_name = v.step_name,
        sql_message_id = 0,
        sql_severity = 0,
        message = N'oer test: history written by test.sql',
        run_status = v.run_status,
        run_date = CONVERT(integer, CONVERT(char(8), v.start_label, 112)),
        run_time = DATEPART(HOUR, v.start_label) * 10000 + DATEPART(MINUTE, v.start_label) * 100 + DATEPART(SECOND, v.start_label),
        run_duration = v.run_duration,
        operator_id_emailed = 0,
        operator_id_netsent = 0,
        operator_id_paged = 0,
        retries_attempted = 0,
        server = N'oer-test'
    FROM
    (
        VALUES
            (1, @xh_job_k, 0, N'k-b', 1, DATEADD(HOUR, -60, @xh_base), 100),
            (2, @xh_job_k, 0, N'k-c', 1, DATEADD(HOUR, -40, @xh_base), 100),
            (3, @xh_job_k, 0, N'k-e', 1, DATEADD(HOUR, -28, @xh_base), 100),
            (4, @xh_job_k, 1, N'k-fail', 0, @xh_u_local, 0),
            (5, @xh_job_k, 0, N'k-outcome', 0, @xh_u_local, 0),
            (6, @xh_job_k, 2, N'k-tie', 1, DATEADD(HOUR, -100, @xh_base), 100),
            (7, @xh_job_k, 0, N'k-oldest', 1, DATEADD(HOUR, -100, @xh_base), 100),
            (8, @xh_job_n, 1, N'n-fail', 0, @xh_u_zone, 0),
            (9, @xh_job_n, 0, N'n-outcome', 0, @xh_u_zone, 0),
            (10, @xh_job_n, 0, N'n-old', 1, DATEADD(HOUR, -50, @xh_base), 100)
    ) AS v (n, job_id, step_id, step_name, run_status, start_label, run_duration)
    ORDER BY
        v.n;

    SELECT
        @s = CONVERT(nvarchar(30), @xh_since, 126) + N'Z';

    /* 1: the events of job k, and its coverage */
    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xh_got =
            STRING_AGG
            (
                CONVERT(nvarchar(max), e.kind + N':' + e.step_name + N':' + CONVERT(nvarchar(11), e.step_id) + N':' + ISNULL(e.job_outcome, N'null') + N':' + ISNULL(e.started, N'null')),
                N'|'
            )
            WITHIN GROUP
            (
                ORDER BY
                    e.step_id,
                    e.kind
            )
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        step_id integer '$.step_id',
        step_name nvarchar(200) '$.step_name',
        job_outcome varchar(20) '$.job_outcome',
        started varchar(40) '$.started'
    ) AS e
    WHERE e.job_name = N'oer-test-order-k';

    SELECT
        @xh_expected =
            N'job_failed:k-outcome:0:failed:' + REPLACE(CONVERT(varchar(23), @xh_u, 121), ' ', 'T') + N'.000+00:00' +
            N'|step_failed:k-fail:1:failed:' + REPLACE(CONVERT(varchar(23), @xh_u, 121), ' ', 'T') + N'.000+00:00';

    IF ISNULL(@xh_got, N'') <> @xh_expected
    OR ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.reason'), N'') LIKE N'%oer-test-order-k%'
    BEGIN
        SELECT
            @fail_message =
                N'case 32: the events of the job whose oldest rows have the highest instance_id are not what the read of every row gave, or the job is named as one whose history was trimmed (got ' +
                ISNULL(@xh_got, N'no events') + N', expected ' + @xh_expected + N', reason names the job ' +
                CASE WHEN ISNULL(JSON_VALUE(@r, '$.parts.failed_jobs.reason'), N'') LIKE N'%oer-test-order-k%' THEN N'yes' ELSE N'no' END + N').';

        THROW 51290, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 32 (#4): an out-of-order history gives the events of the read of every row, and its oldest row keeps the job covered', 0, 1) WITH NOWAIT;

    /* 2: the events of job n, whose raw local time is 12 hours before @since */
    EXECUTE dbo.overnight_events_reader
        @blocked_process_session = N'oer_test_blocked_process',
        @server_time_zone = N'Dateline Standard Time',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xh_got =
            STRING_AGG
            (
                CONVERT(nvarchar(max), e.kind + N':' + e.step_name + N':' + CONVERT(nvarchar(11), e.step_id) + N':' + ISNULL(e.job_outcome, N'null') + N':' + ISNULL(e.started, N'null')),
                N'|'
            )
            WITHIN GROUP
            (
                ORDER BY
                    e.step_id,
                    e.kind
            )
    FROM OPENJSON(@r, '$.parts.failed_jobs.events')
    WITH
    (
        kind varchar(20) '$.kind',
        job_name sysname '$.job_name',
        step_id integer '$.step_id',
        step_name nvarchar(200) '$.step_name',
        job_outcome varchar(20) '$.job_outcome',
        started varchar(40) '$.started'
    ) AS e
    WHERE e.job_name = N'oer-test-order-n';

    SELECT
        @xh_expected =
            N'job_failed:n-outcome:0:failed:' + REPLACE(CONVERT(varchar(23), @xh_u, 121), ' ', 'T') + N'.000+00:00' +
            N'|step_failed:n-fail:1:failed:' + REPLACE(CONVERT(varchar(23), @xh_u, 121), ' ', 'T') + N'.000+00:00';

    IF ISNULL(@xh_got, N'') <> @xh_expected
    BEGIN
        SELECT
            @fail_message =
                N'case 32: the events of a job whose raw local time is 12 hours before @since (a zone 12 hours behind UTC) are not what the read of every row gave (got ' +
                ISNULL(@xh_got, N'no events') + N', expected ' + @xh_expected + N').';

        THROW 51291, @fail_message, 1;
    END;

    RAISERROR(N'PASS case 32 (#4): a run whose raw local time is 12 hours before @since is read, in a zone 12 hours behind UTC', 0, 1) WITH NOWAIT;

    /* 3: the rows of #job_history of the two jobs, counted by a copy of the reader */
    IF (LEN(@xr_def) - LEN(REPLACE(@xr_def, @xh_marker, N''))) / LEN(@xh_marker) <> 1
    BEGIN
        THROW 51292, N'case 32: the installed procedure has no single comment that follows the insert of #job_history, so the test cannot make its copy.', 1;
    END;

    DROP TABLE IF EXISTS dbo.oer_test_history_kept;

    CREATE TABLE
        dbo.oer_test_history_kept
    (
        job_id uniqueidentifier NOT NULL,
        step_name nvarchar(128) NOT NULL
    );

    /* the marker is inside a comment: the copy closes it, writes the rows, and opens another */
    SELECT
        @xh_sql = STUFF(@xr_def, @xr_head, LEN(N'dbo.overnight_events_reader'), N'dbo.oer_test_reader_history');

    SELECT
        @xh_sql = REPLACE(@xh_sql, @xh_marker, @xh_marker + N' */ INSERT dbo.oer_test_history_kept (job_id, step_name) SELECT h.job_id, h.step_name FROM #job_history AS h; /*');

    DROP PROCEDURE IF EXISTS dbo.oer_test_reader_history;

    EXECUTE sys.sp_executesql
        @xh_sql;

    EXECUTE dbo.oer_test_reader_history
        @blocked_process_session = N'oer_test_blocked_process',
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @xh_got =
            STRING_AGG(CONVERT(nvarchar(max), k.step_name), N',')
            WITHIN GROUP
            (
                ORDER BY
                    k.step_name
            )
    FROM dbo.oer_test_history_kept AS k
    WHERE k.job_id IN (@xh_job_k, @xh_job_n);

    SELECT
        @xh_expected = N'k-fail,k-oldest,k-outcome,k-tie,n-fail,n-old,n-outcome';

    IF ISNULL(@xh_got, N'') <> @xh_expected
    BEGIN
        SELECT
            @fail_message =
                N'case 32: the history read did not keep exactly the rows that can reach the window and the oldest rows of each job (kept ' +
                ISNULL(@xh_got, N'none') + N', expected ' + @xh_expected + N').';

        THROW 51293, @fail_message, 1;
    END;

    DROP TABLE dbo.oer_test_history_kept;

    DROP PROCEDURE dbo.oer_test_reader_history;

    RAISERROR(N'PASS case 32 (#4): the history read keeps the rows that can reach the window, and the oldest rows of each job, and no others', 0, 1) WITH NOWAIT;
END TRY
BEGIN CATCH
    IF @impersonating = 1
    BEGIN
        REVERT;
    END;

    SELECT
        @fail_message =
            N'FAILED in case ' +
            CONVERT(nvarchar(11), @case) +
            N': error ' +
            CONVERT(nvarchar(11), ERROR_NUMBER()) +
            N': ' +
            ERROR_MESSAGE();
END CATCH;

EXECUTE #oer_test_cleanup;

/*
The cleanup put the saved settings back and emptied the table, so it goes too
*/
IF NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.oer_test_saved_setting AS s
)
BEGIN
    DROP TABLE dbo.oer_test_saved_setting;
END;

IF @fail_message IS NOT NULL
BEGIN
    THROW 51000, @fail_message, 1;
END;

IF @skipped > 0
BEGIN
    RAISERROR(N'ALL CASES PASSED, %d SKIPPED', 0, 1, @skipped) WITH NOWAIT;
END;
ELSE
BEGIN
    RAISERROR(N'ALL CASES PASSED', 0, 1) WITH NOWAIT;
END;
GO
