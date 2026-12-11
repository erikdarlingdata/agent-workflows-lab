/*
Restart test for overnight-events-reader. Run it after install.sql, in the
database named AgentWorkflowsLab, as a sysadmin of a throwaway test instance,
and run it last: it stops and starts system_health, so the deadlocks from
before the restart are no longer covered for any window that starts before it.
It refuses any other database name. plant_defects.py runs it only for a plant of its restart kind (plants 86 to 91), last in a full run.

A restart of system_health keeps its old event files, so the oldest event they
hold is from before the restart, and only the start of the session shows the
hole. The test checks:
    a window that starts before the restart  deadlocks not_collected, covered
                                             from the restart, never ok or empty
                                             (from the start of the restart's
                                             second, 400 ms before it, and 1
                                             second before it)
    a window that starts after the restart   deadlocks ok or empty, covered from
                                             @since
The windows are placed from the start of the restarted session, not from a second
reading of the clock (#680), except that where the start is create_time on a build whose
tick count gains they are placed from the first file of the new run (#17). Windows 1 and 1b
run twice, the second time with the start read 900 ms or more late and the bound at 1500 ms (the
PASS lines say "forced"), so that branch runs on every build that does not reach it by itself.
That start is the later of create_time and the smaller
of c and the time in the name of the file the session writes to now, read by this
test by the rule of the reader, which is the start the reader states. c is
create_time plus the gain of the tick count over the clock since the instance
started. create_time alone is not a steady start on the Linux build the CI
container runs: it moves earlier as the tick count gains on the clock, so two reads of
one session differed by 157 and 226 ms in two CI runs, the reader's covered_from read
364, 404 and 524 ms before the first read in three failures, and one failure read a
start 1 s early (#722, #735). The time in the file name does not move after the file is
made, so covered_from is checked within 250 ms of the start (1500 ms where the start is
create_time on a build whose gain is above 0, because create_time moves in steps there). The test
prints one INFO line on every run with create_time, c, the time of the current file and
the gain, so a log shows how far each is from the others.
The test restarts system_health once and lists the numbers in the file names before and
after its own restart: the files that are new are the restarted run, and the smallest is
its first file, made by the restart. covered_from earlier than 50 ms before the time in
that file's name fails on every build, which a reader with no floor reaches on the build
that drifts (where the reader takes create_time as the start, create_time is 0 to 24 ms
before that time, so the 50 ms is the slack that needs), and covered_from before the
restart was issued fails too. The
restart is issued 850 to 880 ms into a second, so a reader that cuts the start to the
second answers 850 ms or more before the start.

It changes the instance while it runs:
    session system_health  stopped and started again, and started again at the
                           end when a check fails after the stop

Every check raises an error, number 51200 or more, that names the check. With
sqlcmd -b the exit code is not 0. The last line it prints is RESTART TEST
PASSED. If that line is missing, the test failed.

sqlcmd starts a session with QUOTED_IDENTIFIER OFF, and the XML methods of the
reader need it ON, so the script sets it first.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT ON;

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    THROW 51201, N'test-restart.sql runs only in a database named AgentWorkflowsLab.', 1;
END;

IF OBJECT_ID(N'dbo.overnight_events_reader', N'P') IS NULL
BEGIN
    THROW 51202, N'overnight-events-reader is not installed. Run install.sql first.', 1;
END;

IF ISNULL(IS_SRVROLEMEMBER(N'sysadmin'), 0) <> 1
BEGIN
    THROW 51203, N'test-restart.sql needs sysadmin on a test instance: it stops and starts system_health.', 1;
END;
GO

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT ON;

DECLARE
    @sh_file nvarchar(400) = NULL,
    @sh_pattern nvarchar(400) = NULL,
    @sh_oldest datetime2(3) = NULL,
    @before_restart datetime2(3) = NULL,
    @covered_from datetime2(3) = NULL,
    @started_utc datetime2(3) = NULL,
    @create_time datetime2(3) = NULL,
    @create_utc datetime2(3) = NULL,
    @converted datetime2(3) = NULL,
    @issued_utc datetime2(3) = NULL,
    @sh_file_now nvarchar(400) = NULL,
    @name_text nvarchar(400) = NULL,
    @cur_ticks bigint = NULL,
    @cur_utc datetime2(3) = NULL,
    @first_ticks bigint = NULL,
    @first_utc datetime2(3) = NULL,
    @gain_ms bigint = NULL,
    @c_utc datetime2(3) = NULL,
    @cand_utc datetime2(3) = NULL,
    @since_case datetime2(3) = NULL,
    @case_name nvarchar(60) = NULL,
    @s nvarchar(40) = NULL,
    @r nvarchar(max) = NULL,
    @info nvarchar(900) = NULL,
    @zone sysname = NULL,
    @bound_ms integer = 250,
    @window_base datetime2(3) = NULL,
    @pass integer = 1,
    @passes integer = 1,
    @late_ms integer = NULL,
    @pass_label nvarchar(80) = N'',
    @real_started_utc datetime2(3) = NULL,
    @sql nvarchar(max) = N'',
    @def nvarchar(max) = NULL,
    @fix_start datetime2(3) = NULL,
    @fix_create datetime2(3) = NULL,
    @fail_message nvarchar(2048) = NULL;

/* The numbers in the names of the files of the run before the restart */
DECLARE @made_before TABLE
(
    made bigint NOT NULL
);

BEGIN TRY
    SELECT
        @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'system_health'
    AND   t.target_name = N'event_file';

    IF @sh_file IS NULL
    BEGIN
        THROW 51204, N'system_health is not running with an event_file target on this instance, so there is nothing to restart.', 1;
    END;

    SELECT
        @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

    SELECT
        @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

    /*
    The files of the run before the restart, as the numbers in their names (when each
    was made, in 100 ns since 1601-01-01 UTC): every file that holds an event, and the
    file the session writes to now, which may hold none yet. After the restart the
    files whose number is not in this list are the files of the new run, and the
    smallest of them is its first file, the one the restart made. Finding it by this
    difference needs no time and no wait: a file of the old run is never new, however
    close it was made to the restart.
    */
    INSERT
        @made_before
    (
        made
    )
    SELECT
        m.made
    FROM
    (
        SELECT
            made = TRY_CONVERT(bigint, REPLACE(CASE WHEN CHARINDEX(N'_', REVERSE(n.file_name)) > 1 THEN RIGHT(n.file_name, CHARINDEX(N'_', REVERSE(n.file_name)) - 1) END, N'.xel', N''))
        FROM
        (
            SELECT
                f.file_name
            FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
            GROUP BY
                f.file_name
            UNION
            SELECT
                @sh_file
        ) AS n
    ) AS m
    WHERE m.made IS NOT NULL;

    /* The window of the first check starts now, so the files keep an event from before it */
    WAITFOR DELAY '00:00:01';

    SELECT
        @before_restart = CONVERT(datetime2(3), SYSUTCDATETIME());

    IF @sh_oldest IS NULL
    OR @sh_oldest >= @before_restart
    BEGIN
        THROW 51205, N'the system_health files hold no event from before the test, so the restart would not leave a hole behind old files.', 1;
    END;

    WAITFOR DELAY '00:00:01';

    /*
    The start of the restarted session is read by the rule of the reader: the later
    of create_time (as UTC and as local time, unless after now) and the smaller of c
    and the time in the name of the file the session writes to now, where c is
    create_time plus the gain of the tick count over the clock since the instance
    started. The windows below sit against that start and not against a second
    reading of the clock (#680). create_time alone moves earlier on the Linux build
    of the CI container as the tick count gains on the clock, by 0.8 s to 1.6 s and
    growing in the runs measured, so a reference read from it would drift under the
    reader (#722, #735). The file name does not move, and c is never early: it is
    late by the gain before the session started, which is why a restarted session
    reads the file name time instead (the file is made at the restart, before c).
    The restart is issued 850 to 880 ms into a second and the session starts some
    tens of milliseconds after it, so the start of that second is 850 ms or more
    before the start of the session, and a reader that cuts the start to the second
    is shown by a window that starts there. It is one restart: every restart rolls
    the event files, and a few more would take the events from before the test.
    */
    WHILE DATEPART(MILLISECOND, SYSUTCDATETIME()) NOT BETWEEN 850 AND 880
    BEGIN
        WAITFOR DELAY '00:00:00.005';
    END;

    SELECT
        @issued_utc = CONVERT(datetime2(3), SYSUTCDATETIME());

    ALTER EVENT SESSION system_health ON SERVER STATE = STOP;

    ALTER EVENT SESSION system_health ON SERVER STATE = START;

    /*
    The restart rolls the event files. When it removed the only file that held an
    event from before the test (a second run on one instance, back to back), the
    files no longer reach back past the windows, and the reader would be right to
    answer as it does. That is set-up, not a reader fault, so it is 51205 and not
    51206.
    */
    SELECT
        @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f;

    IF @sh_oldest IS NULL
    OR @sh_oldest >= @before_restart
    BEGIN
        THROW 51205, N'the system_health files hold no event from before the test, so the restart would not leave a hole behind old files.', 1;
    END;

    SELECT
        @create_time = s.create_time
    FROM sys.dm_xe_sessions AS s
    WHERE s.name = N'system_health';

    SELECT
        @converted = DATEADD(MINUTE, 0 - DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), @create_time);

    SELECT
        @create_utc =
            CASE
                WHEN @create_time > @converted
                AND  @create_time <= CONVERT(datetime2(3), SYSUTCDATETIME())
                THEN @create_time
                ELSE @converted
            END;

    SELECT
        @sh_file_now = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON t.event_session_address = s.address
    WHERE s.name = N'system_health'
    AND   t.target_name = N'event_file';

    /*
    The time of the file the session writes to now: the number after the last _ and
    before the first . after it. A name with no _ or no . there gives no text, and
    that stops here with the named error and not on an error of RIGHT or LEFT (the
    reader has its own parse for such a name). A number before 2000 is no time.
    */
    SELECT
        @name_text =
            CASE
                WHEN CHARINDEX(N'_', REVERSE(@sh_file_now)) > 1
                THEN RIGHT(@sh_file_now, CHARINDEX(N'_', REVERSE(@sh_file_now)) - 1)
            END;

    SELECT
        @name_text =
            CASE
                WHEN CHARINDEX(N'.', @name_text) > 0
                THEN LEFT(@name_text, CHARINDEX(N'.', @name_text) - 1)
            END;

    IF @name_text IS NULL
    OR LEN(@name_text) NOT BETWEEN 1 AND 18
    OR @name_text LIKE N'%[^0-9]%'
    OR TRY_CONVERT(bigint, @name_text) < 125911584000000000
    BEGIN
        SELECT
            @fail_message =
                N'restart: the file system_health writes to has no number in its name after the last _ and before the first . after it, so the start the reader states cannot be read from it. file now ' +
                ISNULL(@sh_file_now, N'(none)') +
                N'.';

        THROW 51210, @fail_message, 1;
    END;

    SELECT
        @cur_ticks = CONVERT(bigint, @name_text);

    SELECT
        @cur_utc =
            DATEADD
            (
                MILLISECOND,
                CONVERT(integer, (@cur_ticks % 864000000000) / 10000),
                DATEADD
                (
                    DAY,
                    CONVERT(integer, @cur_ticks / 864000000000),
                    CONVERT(datetime2(3), N'16010101', 112)
                )
            );

    /*
    The first file of the restarted run: the smallest number of the files that hold
    an event, and the file written to now, that was not in the list from before the
    restart.
    */
    SELECT
        @first_ticks = MIN(m.made)
    FROM
    (
        SELECT
            made = TRY_CONVERT(bigint, REPLACE(CASE WHEN CHARINDEX(N'_', REVERSE(n.file_name)) > 1 THEN RIGHT(n.file_name, CHARINDEX(N'_', REVERSE(n.file_name)) - 1) END, N'.xel', N''))
        FROM
        (
            SELECT
                f.file_name
            FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
            GROUP BY
                f.file_name
            UNION
            SELECT
                @sh_file_now
        ) AS n
    ) AS m
    WHERE m.made >= 125911584000000000
    AND   NOT EXISTS
          (
              SELECT
                  1/0
              FROM @made_before AS b
              WHERE b.made = m.made
          );

    IF @first_ticks IS NULL
    BEGIN
        THROW 51212, N'restart: the restart made no file that was not there before it, so the first file of the restarted run cannot be found.', 1;
    END;

    SELECT
        @first_utc =
            DATEADD
            (
                MILLISECOND,
                CONVERT(integer, (@first_ticks % 864000000000) / 10000),
                DATEADD
                (
                    DAY,
                    CONVERT(integer, @first_ticks / 864000000000),
                    CONVERT(datetime2(3), N'16010101', 112)
                )
            );

    /*
    The start by the rule: the later of create_time and the smaller of c and the time
    of the file written to now (a time after now is no reading). With a gain of 0 or
    less c is not after create_time, so the start is create_time, as on Windows.
    The gain is read in UTC on both sides (#730), as the reader reads it:
    sqlserver_start_time is local time, converted by the reader's rule for a local time
    (the smaller of the offsets at it and an hour after it, in the zone of the server)
    and compared with SYSUTCDATETIME(), so a daylight saving change since the instance
    started does not move it by an hour. With no zone name there is no gain, and the
    start is the later of create_time and the time of the file written to now.
    */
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
    END;

    SELECT
        @c_utc =
            CASE
                WHEN @gain_ms BETWEEN -2000000000 AND 2000000000
                THEN DATEADD(MILLISECOND, CONVERT(integer, @gain_ms), @create_utc)
            END;

    SELECT
        @started_utc = @create_utc,
        @cand_utc = @c_utc;

    IF @cur_utc <= CONVERT(datetime2(3), SYSUTCDATETIME())
    AND (@cand_utc IS NULL OR @cur_utc < @cand_utc)
    AND (@c_utc IS NOT NULL OR @zone IS NULL)
    BEGIN
        SELECT
            @cand_utc = @cur_utc;
    END;

    IF @cand_utc > @started_utc
    BEGIN
        SELECT
            @started_utc = @cand_utc;
    END;

    /*
    The bound on covered_from against the start read here. It is 250 ms where the start
    is the time of the file (that time does not move after the file is made), and on
    Windows, where create_time holds. Where the start is create_time on a build whose
    tick count gains on the clock (a gain above 0), create_time itself moves in steps of
    about 920 ms every 30 s and read up to 946 ms after the first file of the new run in
    one run (#730), so a second read by the reader can differ from this one by a step:
    the bound is 1500 ms there. The start is the rule's from the values read here, and
    no set-up check stops on where create_time lies against the first file.
    */
    IF @started_utc = @create_utc
    AND @gain_ms > 0
    BEGIN
        SELECT
            @bound_ms = 1500;
    END;

    /* The values of the start, on every run, so a log shows how far create_time and c are from the file time */
    SELECT
        @info =
            N'INFO restart: create_time ' +
            ISNULL(CONVERT(varchar(23), @create_utc, 121), N'(none)') +
            N', c ' +
            ISNULL(CONVERT(varchar(23), @c_utc, 121), N'(none)') +
            N', current file time ' +
            ISNULL(CONVERT(varchar(23), @cur_utc, 121), N'(none)') +
            N', gain ' +
            ISNULL(CONVERT(varchar(20), @gain_ms), N'(none)') +
            N' ms (UTC, zone ' + ISNULL(@zone, N'(none)') + N'), first file of the new run ' +
            ISNULL(CONVERT(varchar(23), @first_utc, 121), N'(none)') +
            N', restart issued ' +
            ISNULL(CONVERT(varchar(23), @issued_utc, 121), N'(none)') +
            N', start used ' +
            ISNULL(CONVERT(varchar(23), @started_utc, 121), N'(none)') +
            N', start from ' +
            CASE WHEN @started_utc = @create_utc THEN N'create_time' ELSE N'the file time or c' END +
            N', bound ' +
            CONVERT(varchar(10), @bound_ms) +
            N' ms';

    RAISERROR(N'%s', 0, 1, @info) WITH NOWAIT;

    IF @create_time IS NULL
    BEGIN
        THROW 51208, N'restart: system_health has no create_time in sys.dm_xe_sessions after the restart, so the start cannot be read.', 1;
    END;

    /*
    Restart 1 and 1b run once with the start as read above, and once more with the start
    read 900 to 1001 ms late and the bound at 1500 ms (#17). The second pass is the branch of a
    build whose tick count gains on the clock and whose start is create_time, where create_time
    moves in steps and the start read here can be late by up to 946 ms against the first file
    of the new run (#730). create_time is read from sys.dm_xe_sessions, which the test cannot
    move, so no run on a build where the start is the time of a file, or on Windows, reaches
    that branch by itself: the second pass moves the start read here instead, and the reader
    reads the real one. It runs where the first pass has the bound of 250 ms. Where the first
    pass has the bound of 1500 ms, the branch has run and a shift of 900 ms or more on top of a start
    that is already late would pass the bound of 1500 ms for no reason of the reader.
    */
    SELECT
        @real_started_utc = @started_utc;

    IF @bound_ms = 250
    BEGIN
        SELECT
            @passes = 2;
    END;

    DECLARE @cases TABLE
    (
        case_name nvarchar(60) NOT NULL,
        since_utc datetime2(3) NOT NULL
    );

    WHILE @pass <= @passes
    BEGIN
        DELETE @cases;

        IF @pass = 2
        BEGIN
            /*
            The lag is 900 ms, the late read of create_time in the repro of #17, or up to 1001 ms
            where 900 ms would leave the start in the same second as the real one. It puts the
            start into the next second, so a window "at the start of the second of the restart"
            placed from this start is after the start the reader reads on every run, and the
            placement from the first file is what keeps it before.
            */
            SELECT
                @late_ms = CASE WHEN DATEPART(MILLISECOND, @real_started_utc) < 100 THEN 1001 - DATEPART(MILLISECOND, @real_started_utc) ELSE 900 END;

            SELECT
                @started_utc = DATEADD(MILLISECOND, @late_ms, @real_started_utc),
                @bound_ms = 1500,
                @pass_label = N' (forced: the start read ' + CONVERT(nvarchar(10), @late_ms) + N' ms late, bound 1500 ms)';

            SELECT
                @info =
                    N'INFO restart: second pass of restart 1 and 1b with the start read ' + CONVERT(varchar(10), @late_ms) +
                    N' ms late (start used ' + CONVERT(varchar(23), @started_utc, 121) +
                    N', first file of the new run ' + ISNULL(CONVERT(varchar(23), @first_utc, 121), N'(none)') +
                    N'), the branch of create_time as the start on a build whose tick count gains';

            RAISERROR(N'%s', 0, 1, @info) WITH NOWAIT;
        END;

        /*
        Restart 2 below reads a window that starts 1 second before its call, and the reader
        answers not_collected for it when that @since is before the start (the session did not
        run then). So the clock has to be at least 1 second plus the bound past the start
        read here (the reader's start can differ from this one by the bound), with 100 ms to
        spare, before that call. A single 2 second WAITFOR here would be a timer wait that can
        end early by the clock where the tick count gains on it (#17), and a correct reader then
        fails restart 2 with 51207, not_collected. The loop reads SYSUTCDATETIME(), the
        clock the reader takes its now from, so a wait that ends early only goes round again.
        The calls of restart 1 and 1b after it only add time.
        */
        WHILE SYSUTCDATETIME() < DATEADD(MILLISECOND, 1100 + @bound_ms, @started_utc)
        BEGIN
            WAITFOR DELAY '00:00:00.020';
        END;

        /*
        Windows that start before the restart: the files reach back past @since, the
        session does not: the start of the second of the restart (850 ms or more before
        it), 400 ms before it, and 1 second before it. The 400 ms window shows a
        reader that compares its start with @since 400 ms or more early while stating
        the right covered_from, which the cut to the second does not reach. Each case is
        not_collected from the restart, never ok or empty.

        Where the start is create_time on a build whose tick count gains (the bound is above
        250 ms), create_time moves in steps and read up to 946 ms after the first file of the
        new run (#730), so a window placed from the start read here can sit after the start
        the reader reads, and a good reader answers it covered. The windows are placed from the
        first file of the new run there, less 50 ms, which does not move. The reader's start is
        create_time, which is 0 to 24 ms before the time of that file, and the check on
        covered_from takes a start down to 50 ms before it, so a window cut to the second or
        placed before the base, from the file time itself, can be 24 ms after the start of the
        reader, and a good reader answers it covered (#17). Where the start is the time of a
        file, or on Windows, the start is steady, and the windows stay placed from it. On a build
        where that start is not reached by itself, the second pass (the start read late, bound
        1500 ms) places them from the first file, so every run shows the placement: the PASS
        lines of that pass say "forced".
        */
        SELECT
            @window_base =
                CASE
                    WHEN @bound_ms > 250 AND @first_utc < @started_utc
                    THEN DATEADD(MILLISECOND, -50, @first_utc)
                    ELSE @started_utc
                END;

        INSERT
            @cases
        (
            case_name,
            since_utc
        )
        VALUES
            (N'the start of the second of the restart', DATEADD(MILLISECOND, 0 - DATEPART(MILLISECOND, @window_base), @window_base)),
            (N'400 milliseconds before the restart', DATEADD(MILLISECOND, -400, @window_base)),
            (N'1 second before the restart', DATEADD(SECOND, -1, @window_base));

        DECLARE before_cases CURSOR LOCAL FAST_FORWARD FOR
            SELECT
                c.case_name,
                c.since_utc
            FROM @cases AS c
            ORDER BY
                c.since_utc;

        OPEN before_cases;

        FETCH NEXT FROM before_cases INTO @case_name, @since_case;

        WHILE @@FETCH_STATUS = 0
        BEGIN
            SELECT
                @s = CONVERT(nvarchar(30), @since_case, 126) + N'Z';

            EXECUTE dbo.overnight_events_reader
                @since = @s,
                @output = 'none',
                @result_json = @r OUTPUT;

            SELECT
                @covered_from = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

            IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
            OR @covered_from IS NULL
            OR ABS(DATEDIFF_BIG(MILLISECOND, @covered_from, @started_utc)) > @bound_ms
            OR @covered_from < DATEADD(MILLISECOND, -50, @issued_utc)
            OR @covered_from < DATEADD(MILLISECOND, -50, @first_utc)
            OR ISNULL(JSON_VALUE(@r, '$.status'), '') IN ('ok', 'empty')
            BEGIN
                SELECT
                    @fail_message =
                        N'restart' + @pass_label + N': a window that starts ' + @case_name + N' of system_health was not not_collected from the restart. status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                        N', covered_from ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                        N', restart ' +
                        REPLACE(CONVERT(varchar(23), @started_utc, 121), ' ', 'T') +
                        N'+00:00, issued ' +
                        REPLACE(CONVERT(varchar(23), @issued_utc, 121), ' ', 'T') +
                        N'+00:00, first file of the new run ' +
                        REPLACE(CONVERT(varchar(23), @first_utc, 121), ' ', 'T') +
                        N'+00:00, current file time ' +
                        REPLACE(CONVERT(varchar(23), @cur_utc, 121), ' ', 'T') +
                        N'+00:00, c ' +
                        ISNULL(CONVERT(varchar(23), @c_utc, 121), N'(none)') +
                        N', gain ' +
                        ISNULL(CONVERT(varchar(20), @gain_ms), N'(none)') +
                        N' ms, create_time then ' +
                        ISNULL(CONVERT(varchar(23), @create_time, 121), N'(none)') +
                        N', create_time now ' +
                        ISNULL(CONVERT(varchar(23), (SELECT s.create_time FROM sys.dm_xe_sessions AS s WHERE s.name = N'system_health'), 121), N'(none)') +
                        N', reason ' +
                        ISNULL(CONVERT(nvarchar(500), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'(none)') +
                        N'.';

                THROW 51206, @fail_message, 1;
            END;

            FETCH NEXT FROM before_cases INTO @case_name, @since_case;
        END;

        CLOSE before_cases;

        DEALLOCATE before_cases;

        RAISERROR(N'PASS restart 1%s: a window that starts before a restart of system_health, from the start of its second to 1 second before it, is not_collected from the restart', 0, 1, @pass_label) WITH NOWAIT;

        /*
        A window that starts just after the restart is covered from @since. It is placed from
        @window_base, the first file of the new run where the start can read late, so that it is
        in the past for any lag of create_time that the bound allows (#17): from the start read
        here it was 1650 ms after a start that can be 946 ms late, and the clock was not past it
        until the loop below had waited for it.
        */
        SELECT
            @since_case = DATEADD(MILLISECOND, 400 + (@bound_ms - 250), @window_base);

        SELECT
            @s = CONVERT(nvarchar(30), @since_case, 126) + N'Z';

        /*
        The reader answers precondition for a @since after its own clock ("@since is in the
        future"), and this @since is 400 ms (1650 ms where the bound is 1500) after the
        start, so the clock has to be past it before the call. The wait before restart 1 (1100 ms
        plus the bound past the start) already covers it, and this loop is the guard that stays if
        either offset changes. Without that wait the only time spent would be the three calls of
        restart 1. On the Linux build of the CI container the tick count can run ahead of the
        clock (the gain of the INFO line), and with a gain of about 55 s the window starts
        1650 ms after the start and this call reads precondition, because it comes before the
        clock is past @since_case (run 48332404806).
        The window is placed from @window_base (#17), so where the start read here is late
        (900 ms or more late in the second pass, and in a repro of #17), the window is still no later than
        the first file of the new run plus 1600 ms, which is past the start the reader reads and
        before now with no wait at all: the clock wait before restart 1 already put the clock 2600 ms
        past the start read here. The wait is on SYSUTCDATETIME(), the clock the reader reads.
        */
        WHILE SYSUTCDATETIME() <= DATEADD(MILLISECOND, 100, @since_case)
        BEGIN
            WAITFOR DELAY '00:00:00.020';
        END;

        EXECUTE dbo.overnight_events_reader
            @since = @s,
            @output = 'none',
            @result_json = @r OUTPUT;

        SELECT
            @covered_from = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

        IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
        OR @covered_from IS NULL
        OR @covered_from <> @since_case
        BEGIN
            SELECT
                @fail_message =
                    N'restart' + @pass_label + N': a window that starts 400 ms after a restart of system_health was not ok or empty from @since. status ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                    N', covered_from ' +
                    ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                    N', restart ' +
                    REPLACE(CONVERT(varchar(23), @started_utc, 121), ' ', 'T') +
                    N'+00:00.';

            THROW 51209, @fail_message, 1;
        END;

        RAISERROR(N'PASS restart 1b%s: a window that starts 400 ms after a restart of system_health is covered from @since', 0, 1, @pass_label) WITH NOWAIT;

        /*
        Restart 1c (#196): a window whose edge is 100 ms after the start the reader states is
        covered from @since. Restart 1b is placed from the first file of the new run, 400 ms (1650
        ms where the bound is 1500) after it, which is after the start plus 1 second on a build
        where create_time is late, so on the 1500 ms branch a reader that compares @since with the
        start plus 1 second passes it (plant 86), and so does one that compares it with the start
        plus 250 or 350 ms (plant 87) on any branch, since 400 ms is after both. This window is
        placed from the start the reader states itself, read by a call with a window from before
        the test, and so does not depend on the branch or on where create_time lies: it is
        before the start plus 250 ms and the start plus 1 second whatever the start is. The start
        is read twice by the reader a few milliseconds apart, and it does not move later in
        that time (create_time moves earlier, and the time of the file moves only at a roll). It
        runs once, in the first pass, since it does not use the bound.
        */
        IF @pass = 1
        BEGIN
            SELECT
                @s = CONVERT(nvarchar(30), @before_restart, 126) + N'Z';

            EXECUTE dbo.overnight_events_reader
                @since = @s,
                @output = 'none',
                @result_json = @r OUTPUT;

            SELECT
                @covered_from = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

            IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
            OR @covered_from IS NULL
            BEGIN
                SELECT
                    @fail_message =
                        N'restart: a window that starts before the test did not give the start of the restarted session. status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                        N', covered_from ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                        N'.';

                THROW 51211, @fail_message, 1;
            END;

            SELECT
                @since_case = DATEADD(MILLISECOND, 100, @covered_from);

            SELECT
                @s = CONVERT(nvarchar(30), @since_case, 126) + N'Z';

            EXECUTE dbo.overnight_events_reader
                @since = @s,
                @output = 'none',
                @result_json = @r OUTPUT;

            IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
            OR TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23)) <> @since_case
            BEGIN
                SELECT
                    @fail_message =
                        N'restart: a window that starts 100 ms after the start the reader states (' +
                        REPLACE(CONVERT(varchar(23), @covered_from, 121), ' ', 'T') +
                        N'+00:00) was not ok or empty from @since. status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                        N', covered_from ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                        N'.';

                THROW 51213, @fail_message, 1;
            END;

            RAISERROR(N'PASS restart 1c: a window that starts 100 ms after the start the reader states is covered from @since', 0, 1) WITH NOWAIT;

            /*
            Restart 1c2 (#123): a window between the start and the start plus 100 ms. Restart 1c puts
            its window exactly 100 ms after the start, so a reader that compares @since with the
            start plus 100 ms reads it covered, as the right reader does (plant 90). A window 50 ms
            after the start is before the start plus 100 ms, and after the start, so it is covered
            from @since by the right reader and not_collected by that one. The start is read twice by
            the reader a few milliseconds apart and does not move later in that time (as for 1c).
            */
            SELECT
                @since_case = DATEADD(MILLISECOND, 50, @covered_from);

            SELECT
                @s = CONVERT(nvarchar(30), @since_case, 126) + N'Z';

            EXECUTE dbo.overnight_events_reader
                @since = @s,
                @output = 'none',
                @result_json = @r OUTPUT;

            IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
            OR TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23)) <> @since_case
            BEGIN
                SELECT
                    @fail_message =
                        N'restart: a window that starts 50 ms after the start the reader states (' +
                        REPLACE(CONVERT(varchar(23), @covered_from, 121), ' ', 'T') +
                        N'+00:00) was not ok or empty from @since. status ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                        N', covered_from ' +
                        ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                        N'.';

                THROW 51216, @fail_message, 1;
            END;

            RAISERROR(N'PASS restart 1c2: a window that starts 50 ms after the start the reader states is covered from @since', 0, 1) WITH NOWAIT;

            /*
            Restart 1e (#123): a window that starts before the oldest event of the files, which is
            from the run before the restart. The reader answers not_collected from the oldest event
            there, and the restart leaves a hole after it, so the answer is covered from the start of
            the restarted session, as for the windows of restart 1 and never from the old event
            (plant 91). The window is 1 second before the oldest event, which is more than 1 second
            before the start since the restart is issued after the oldest event.
            */
            IF @sh_oldest < DATEADD(DAY, -30, SYSUTCDATETIME())
            BEGIN
                RAISERROR(N'SKIP restart 1e: system_health on this server reaches back more than 30 days, so no valid @since starts before its oldest event', 0, 1) WITH NOWAIT;
            END;
            ELSE
            BEGIN
                SELECT
                    @since_case = DATEADD(SECOND, -1, @sh_oldest);

                SELECT
                    @s = CONVERT(nvarchar(30), @since_case, 126) + N'Z';

                EXECUTE dbo.overnight_events_reader
                    @since = @s,
                    @output = 'none',
                    @result_json = @r OUTPUT;

                SELECT
                    @covered_from = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

                IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
                OR @covered_from IS NULL
                OR ABS(DATEDIFF_BIG(MILLISECOND, @covered_from, @started_utc)) > @bound_ms
                OR @covered_from < DATEADD(MILLISECOND, -50, @issued_utc)
                OR @covered_from < DATEADD(MILLISECOND, -50, @first_utc)
                OR ISNULL(JSON_VALUE(@r, '$.status'), '') IN ('ok', 'empty')
                BEGIN
                    SELECT
                        @fail_message =
                            N'restart: a window that starts before the oldest event of the files, from the run before the restart, was not not_collected from the restart. status ' +
                            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                            N', covered_from ' +
                            ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                            N', oldest event ' +
                            REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') +
                            N'+00:00, restart ' +
                            REPLACE(CONVERT(varchar(23), @started_utc, 121), ' ', 'T') +
                            N'+00:00, issued ' +
                            REPLACE(CONVERT(varchar(23), @issued_utc, 121), ' ', 'T') +
                            N'+00:00.';

                    THROW 51217, @fail_message, 1;
                END;

                RAISERROR(N'PASS restart 1e: a window that starts before the oldest event of the files, from the run before the restart, is not_collected from the restart', 0, 1) WITH NOWAIT;
            END;
        END;

        SELECT
            @pass += 1;
    END;

    /*
    Restart 1d (#196): the start of the restarted session is create_time plus the gain of the
    tick count, when the gain is above 0. A build whose tick count lags the clock has no gain, so
    the reader reads create_time there, and a reader that drops the gain (plant 88) or reads
    create_time alone (plant 89) reads the same start and no window above could tell them apart.
    This runs a copy of the reader (as case 25 of test.sql does) with a create_time and a gain
    of its own: create_time 200 ms after the start of the test and a gain of 400 ms, in the UTC
    zone, so the start by the rule is create_time plus 400 ms, 400 ms or more before the first
    file of the new run (the restart is issued 1 second or more after the start of the test). A
    reader with no gain reads the time of the file, 400 ms or more after that, and one that reads
    create_time reads 400 ms before it. It runs on every build
    and every restart, and never skips.
    */
    SELECT
        @def = OBJECT_DEFINITION(OBJECT_ID(N'dbo.overnight_events_reader')),
        @fix_start = DATEADD(DAY, -1, CONVERT(datetime2(3), SYSUTCDATETIME())),
        @fix_create = DATEADD(MILLISECOND, 200, @before_restart);

    IF (LEN(@def) - LEN(REPLACE(@def, N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)', N''))) / LEN(N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)') <> 2
    OR (LEN(REPLACE(@def, N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)', N'')) - LEN(REPLACE(REPLACE(@def, N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)', N''), N'i.sqlserver_start_time', N''))) / LEN(N'i.sqlserver_start_time') < 6
    OR (LEN(@def) - LEN(REPLACE(@def, N'@sh_session_time = s.create_time,', N''))) / LEN(N'@sh_session_time = s.create_time,') <> 1
    OR CHARINDEX(N'dbo.overnight_events_reader', @def) = 0
    BEGIN
        THROW 51215, N'restart: the installed procedure has not the two tick count readings, the instance start in the gain readings, and the one read of create_time that the copy of restart 1d replaces.', 1;
    END;

    SELECT
        @def = STUFF(@def, CHARINDEX(N'dbo.overnight_events_reader', @def), LEN(N'dbo.overnight_events_reader'), N'dbo.oer_restart_reader_gain');

    SELECT
        @def =
            REPLACE
            (
                @def,
                N'(i.ms_ticks - i.sqlserver_start_time_ms_ticks)',
                N'(DATEDIFF_BIG(MILLISECOND, CONVERT(datetime2(3), N''' + REPLACE(CONVERT(varchar(23), @fix_start, 121), ' ', 'T') + N''', 126), SYSUTCDATETIME()) + 400)'
            );

    SELECT
        @def = REPLACE(@def, N'i.sqlserver_start_time', N'CONVERT(datetime2(3), N''' + REPLACE(CONVERT(varchar(23), @fix_start, 121), ' ', 'T') + N''', 126)');

    SELECT
        @def = REPLACE(@def, N'@sh_session_time = s.create_time,', N'@sh_session_time = CONVERT(datetime2(3), N''' + REPLACE(CONVERT(varchar(23), @fix_create, 121), ' ', 'T') + N''', 126),');

    DROP PROCEDURE IF EXISTS dbo.oer_restart_reader_gain;

    EXECUTE sys.sp_executesql
        @def;

    SELECT
        @s = CONVERT(nvarchar(30), @before_restart, 126) + N'Z';

    EXECUTE dbo.oer_restart_reader_gain
        @since = @s,
        @server_time_zone = N'UTC',
        @output = 'none',
        @result_json = @r OUTPUT;

    SELECT
        @covered_from = TRY_CONVERT(datetime2(3), LEFT(ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), ''), 23));

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') <> 'not_collected'
    OR ISNULL(ABS(DATEDIFF_BIG(MILLISECOND, @covered_from, DATEADD(MILLISECOND, 400, @fix_create))), 2000000) > 50
    BEGIN
        SELECT
            @fail_message =
                N'restart: a copy of the reader with a create_time of ' +
                REPLACE(CONVERT(varchar(23), @fix_create, 121), ' ', 'T') +
                N'+00:00 and a gain of 400 ms did not state create_time plus the gain as its start. status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                N', covered_from ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                N', first file of the new run ' +
                REPLACE(CONVERT(varchar(23), @first_utc, 121), ' ', 'T') +
                N'+00:00, current file time ' +
                REPLACE(CONVERT(varchar(23), @cur_utc, 121), ' ', 'T') +
                N'+00:00, reason ' +
                ISNULL(CONVERT(nvarchar(500), JSON_VALUE(@r, '$.parts.deadlocks.reason')), N'(none)') +
                N'.';

        THROW 51214, @fail_message, 1;
    END;

    DROP PROCEDURE dbo.oer_restart_reader_gain;

    RAISERROR(N'PASS restart 1d: a start read with a gain above 0 is create_time plus the gain, not create_time and not the time of the file', 0, 1) WITH NOWAIT;

    /* A window that starts after the restart is covered */
    SELECT
        @s = CONVERT(nvarchar(30), DATEADD(SECOND, -1, SYSUTCDATETIME()), 126) + N'Z';

    EXECUTE dbo.overnight_events_reader
        @since = @s,
        @output = 'none',
        @result_json = @r OUTPUT;

    IF ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), '') NOT IN ('ok', 'empty')
    OR ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), '') <> REPLACE(CONVERT(varchar(23), TRY_CONVERT(datetime2(3), LEFT(@s, LEN(@s) - 1)), 121), ' ', 'T') + '+00:00'
    BEGIN
        SELECT
            @fail_message =
                N'restart: a window that starts after a restart of system_health was not ok or empty from @since. status ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.status'), N'(none)') +
                N', covered_from ' +
                ISNULL(JSON_VALUE(@r, '$.parts.deadlocks.covered_from'), N'(none)') +
                N'.';

        THROW 51207, @fail_message, 1;
    END;

    RAISERROR(N'PASS restart 2: a window that starts after a restart of system_health is covered from @since', 0, 1) WITH NOWAIT;
END TRY
BEGIN CATCH
    /* The copy of restart 1d is dropped whatever failed */
    DROP PROCEDURE IF EXISTS dbo.oer_restart_reader_gain;

    /* system_health runs again whatever failed */
    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM sys.dm_xe_sessions AS s
        WHERE s.name = N'system_health'
    )
    BEGIN
        ALTER EVENT SESSION system_health ON SERVER STATE = START;
    END;

    THROW;
END CATCH;

RAISERROR(N'RESTART TEST PASSED', 0, 1) WITH NOWAIT;
GO
