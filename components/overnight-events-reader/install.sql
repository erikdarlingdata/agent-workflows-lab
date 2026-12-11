/*
  ___                   _       _     _
 / _ \__   _____ _ __ _ __ (_) __ _| |__ | |_
| | | \ \ / / _ \ '__| '_ \| |/ _` | '_ \| __|
| |_| |\ V /  __/ |  | | | | | (_| | | | | |_
 \___/  \_/ \___|_|  |_| |_|_|\__, |_| |_|\__|
                              |___/
 _____                 _         ____                _
| ____|_   _____ _ __ | |_ ___  |  _ \ ___  __ _  __| | ___ _ __
|  _| \ \ / / _ \ '_ \| __/ __| | |_) / _ \/ _` |/ _` |/ _ \ '__|
| |___ \ V /  __/ | | | |_\__ \ |  _ <  __/ (_| | (_| |  __/ |
|_____| \_/ \___|_| |_|\__|___/ |_| \_\___|\__,_|\__,_|\___|_|

overnight-events-reader: the deadlocks, the blocked process reports and the
failed jobs since a given time, for a server that has no monitoring tool.

Run this script in any user database. It is safe to run again: it holds one
procedure, made with CREATE OR ALTER, and no table. The README is the contract.

Each of the three parts says whether it could see the whole window. A part that
could not see all of it never says ok or empty:
    deadlocks                 system_health, only as far back as its files reach
    blocked_process_reports   only with the server option above 0 and a running
                              session that captures the event
    failed_jobs               only with SQL Server Agent running and msdb history
                              that reaches back to the start of the window

An event whose data is not valid XML is still listed, with its text and no
counts, and the reason of its part says how many there are.

SQL Server 2017 or later: the read of the event files uses the timestamp_utc
column of sys.fn_xe_file_target_read_file.

Objects:
    dbo.overnight_events_reader        read the three parts, as result sets or as JSON
                                       (@help = 1 describes the parameters)
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

/*
An earlier version of this install made an inline function that the procedure
called for every msdb history row. The conversion now runs inside the procedure,
on the rows that can reach the window (#489), so an install over that version
removes the function.
*/
DROP FUNCTION IF EXISTS
    dbo.overnight_events_local_to_utc;
GO

/*
Read the three parts for the window from @since to now.

@since is text, so that a time with no UTC offset is refused instead of read as
UTC. Give it as ISO 8601 with an offset, such as 2026-12-05T00:00:00Z or
2026-12-05T00:00:00+01:00. A datetimeoffset variable also works, because it
turns into text with its offset.

msdb stores job times as server local time with no offset. They are converted
with AT TIME ZONE and @server_time_zone, or with CURRENT_TIMEZONE_ID() when it
is NULL. Before SQL Server 2022, where that function is missing, a NULL
@server_time_zone means the offset of the server clock now, and the output says
that a daylight saving change inside the window moves those times by an hour.

Result: @result_json always holds the JSON document. @output = 'rows' returns
four result sets: the status of each part, then the deadlocks, the blocked
process reports and the failed jobs. @output = 'json' returns the JSON document
as the one result set, in a column named result. @output = 'none' returns no
result set, for a T-SQL caller that reads @result_json. Bad input is status
precondition, never an error. input_problems is a JSON array of strings, one
for each problem.

@blocked_process_session names the Extended Events session that holds the
blocked process reports. NULL takes the running session with an event file
that has run the longest.

@help = 1 returns one row for each parameter, reads nothing, and leaves
@result_json NULL.
*/
CREATE OR ALTER PROCEDURE
    dbo.overnight_events_reader
(
    @since nvarchar(100) = NULL, /*start of the window, ISO 8601 with a UTC offset, at most 31 days ago*/
    @server_time_zone sysname = NULL, /*time zone of the server clock, a name from sys.time_zone_info; NULL reads it from the server*/
    @output varchar(10) = 'rows', /*rows, json or none: what result sets come back*/
    @result_json nvarchar(max) = NULL OUTPUT, /*the JSON document, set on every call but @help = 1*/
    @blocked_process_session sysname = NULL, /*the session to read blocked process reports from; NULL takes the running one with an event file that has run the longest, unfiltered sessions first*/
    @help bit = 0 /*1 describes the parameters and reads nothing*/
)
AS
BEGIN
    SET NOCOUNT ON;

    /*
    XACT_ABORT stays off. The procedure changes nothing, and each part catches its
    own error, so a failed part leaves the other parts readable even when the
    caller runs it inside a transaction.
    */
    SET XACT_ABORT OFF;

    DECLARE
        @version varchar(20) = '1.1',
        @version_date date = '20261206',
        @now_utc datetime2(3) = SYSUTCDATETIME(),
        @lookback_days integer = 31,
        @since_offset datetimeoffset(3) = NULL,
        @since_utc datetime2(3) = NULL,
        @input_problems nvarchar(max) = NULL,
        @time_zone sysname = NULL,
        @time_zone_source nvarchar(100) = NULL,
        @fixed_offset_minutes integer = DATEPART(TZOFFSET, SYSDATETIMEOFFSET()), /*one reading of the clock, so a minute boundary between two readings cannot add a minute*/
        @time_conversion nvarchar(400) = NULL,
        @has_server_state bit = 0,
        @overall_status varchar(20) = NULL,
        @sql nvarchar(max) = N'',

        /* deadlocks */
        @dl_status varchar(20) = NULL,
        @dl_reason nvarchar(max) = NULL,
        @dl_covered_from datetime2(3) = NULL,
        @dl_source nvarchar(max) = NULL,
        @sh_running bit = 0,
        @sh_captures bit = 0,
        @sh_file nvarchar(400) = NULL,
        @sh_pattern nvarchar(400) = NULL,
        @sh_prefix_like nvarchar(1300) = NULL,
        @sh_extension_like nvarchar(1300) = NULL,
        @sh_own_like nvarchar(2620) = NULL,
        @sh_foreign_like nvarchar(2620) = NULL,
        @sh_oldest datetime2(3) = NULL,
        @sh_first_file nvarchar(400) = NULL,
        @sh_first_time datetime2(7) = NULL,
        @sh_one_partition bit = 0,
        @sh_file_before nvarchar(400) = NULL,
        @sh_file_after nvarchar(400) = NULL,
        @sh_oldest_again datetime2(3) = NULL,
        @sh_session_time datetime2(3) = NULL,
        @sh_started_utc datetime2(3) = NULL,
        @sh_name_text nvarchar(400) = NULL,
        @sh_name_utc datetime2(3) = NULL,
        @sh_name_ticks bigint = NULL,
        @sh_cand_utc datetime2(3) = NULL,
        @tick_gain_ms bigint = NULL,
        /* 2000-01-01 as the number in a file name (100 ns since 1601-01-01): a number before it is not a time */
        @min_name_ticks bigint = 125911584000000000,
        @sh_dropped_events bigint = 0,
        @sh_dropped_buffers bigint = 0,
        @dl_count bigint = 0,
        @dl_unparsed bigint = 0,
        @dl_before_start bigint = 0,

        /* blocked process reports */
        @bp_status varchar(20) = NULL,
        @bp_reason nvarchar(max) = NULL,
        @bp_covered_from datetime2(3) = NULL,
        @bp_source nvarchar(max) = NULL,
        @bp_threshold integer = NULL,
        @bp_session sysname = NULL,
        @bp_filter nvarchar(max) = NULL,
        @bp_file nvarchar(400) = NULL,
        @bp_pattern nvarchar(400) = NULL,
        @bp_prefix_like nvarchar(1300) = NULL,
        @bp_extension_like nvarchar(1300) = NULL,
        @bp_own_like nvarchar(2620) = NULL,
        @bp_foreign_like nvarchar(2620) = NULL,
        @bp_session_time datetime2(3) = NULL,
        @bp_started_utc datetime2(3) = NULL,
        @bp_name_text nvarchar(400) = NULL,
        @bp_name_ticks bigint = NULL,
        @bp_cand_utc datetime2(3) = NULL,
        @bp_name_utc datetime2(3) = NULL,
        @bp_dropped_events bigint = 0,
        @bp_dropped_buffers bigint = 0,
        @bp_other_sessions bigint = 0,
        @bp_count bigint = 0,
        @bp_unparsed bigint = 0,
        @bp_before_start bigint = 0,
        @bp_oldest datetime2(3) = NULL,
        @bp_files bigint = 0,
        @bp_file_before nvarchar(400) = NULL,
        @bp_file_after nvarchar(400) = NULL,
        @bp_oldest_again datetime2(3) = NULL,
        @bp_files_again bigint = 0,
        @bp_max_files bigint = NULL,

        /* failed jobs */
        @fj_status varchar(20) = NULL,
        @fj_reason nvarchar(max) = NULL,
        @fj_covered_from datetime2(3) = NULL,
        @fj_source nvarchar(400) = NULL,
        @fj_missing nvarchar(max) = N'',
        @agent_status nvarchar(60) = NULL,
        @agent_status_from nvarchar(100) = NULL,
        @agent_started_utc datetime2(3) = NULL,
        @agent_started_from nvarchar(200) = NULL,
        @agent_login_local datetime2(3) = NULL,
        @server_start_local datetime2(3) = NULL,
        @history_oldest datetime2(3) = NULL,
        @fj_ambiguous bigint = 0,
        @gap_jobs bigint = 0,
        @gap_latest datetime2(3) = NULL,
        @gap_names nvarchar(max) = NULL,
        @fj_count bigint = 0;

    CREATE TABLE
        #parts
    (
        part_order integer NOT NULL,
        part varchar(40) NOT NULL,
        status varchar(20) NOT NULL,
        reason nvarchar(max) NULL,
        covered_from_utc datetime2(3) NULL,
        source nvarchar(max) NULL,
        events_found bigint NOT NULL
    );

    /* One row for each problem with the input, in the order they were found */
    CREATE TABLE
        #input_problems
    (
        problem_id integer IDENTITY(1, 1) NOT NULL,
        problem nvarchar(400) NOT NULL
    );

    /*
    The events keep their text, so an event that is not valid XML is still
    listed: event_xml is NULL for it
    */
    CREATE TABLE
        #deadlocks
    (
        event_time_utc datetime2(3) NOT NULL,
        event_text nvarchar(max) NULL,
        event_xml xml NULL
    );

    CREATE TABLE
        #blocked
    (
        event_time_utc datetime2(3) NOT NULL,
        event_text nvarchar(max) NULL,
        event_xml xml NULL
    );

    CREATE TABLE
        #jobs
    (
        job_id uniqueidentifier NOT NULL,
        job_name sysname NOT NULL,
        created_local datetime2(3) NOT NULL,
        created_utc datetime2(3) NULL
    );

    /*
    instance_id is the key of msdb.dbo.sysjobhistory, and the failed step chain
    below seeks rows by it (#597), so the table is clustered on it.
    */
    CREATE TABLE
        #job_history
    (
        instance_id integer NOT NULL PRIMARY KEY CLUSTERED,
        job_id uniqueidentifier NOT NULL,
        step_id integer NOT NULL,
        step_name sysname NULL,
        run_status integer NOT NULL,
        start_local datetime2(3) NOT NULL,
        duration_seconds bigint NOT NULL,
        message nvarchar(4000) NULL,
        start_utc datetime2(3) NULL,
        start_utc_first datetime2(3) NULL,
        end_utc datetime2(3) NULL,
        start_ambiguous bit NULL
    );

    /*
    The next row of the same job for each history row, worked out once, so the
    failed step chain seeks it by instance_id and never sorts the history again
    for each link (#597).
    */
    CREATE TABLE
        #job_next
    (
        instance_id integer NOT NULL PRIMARY KEY CLUSTERED,
        job_id uniqueidentifier NOT NULL,
        step_id integer NOT NULL,
        run_status integer NOT NULL,
        duration_seconds bigint NOT NULL,
        start_utc_first datetime2(3) NULL,
        start_utc datetime2(3) NULL,
        end_utc datetime2(3) NULL,
        next_instance_id integer NULL
    );

    /*
    msdb local times, each converted to UTC once (#489). The columns are the two
    instants a local time can name, and whether it names two. Which of them a row
    reads as depends on the row's duration and on now, so it is chosen per row below.
    */
    CREATE TABLE
        #local_times
    (
        local_time datetime2(3) NOT NULL PRIMARY KEY CLUSTERED,
        utc_first datetime2(3) NULL,
        utc_last datetime2(3) NULL,
        ambiguous bit NULL
    );

    CREATE TABLE
        #failed
    (
        kind varchar(20) NOT NULL,
        instance_id integer NOT NULL,
        job_name sysname NOT NULL,
        step_id integer NOT NULL,
        step_name sysname NULL,
        job_outcome varchar(20) NOT NULL,
        started_utc datetime2(3) NOT NULL,
        ended_utc datetime2(3) NOT NULL,
        duration_seconds bigint NOT NULL,
        message nvarchar(4000) NULL,
        time_ambiguous bit NOT NULL
    );

    /*
    Input checks. Every problem is listed, and none of them reads as a quiet night.
    */
    IF @since IS NULL
    BEGIN
        INSERT
            #input_problems
        WITH
            (TABLOCK)
        (
            problem
        )
        VALUES
            (N'@since is required.');
    END;
    ELSE
    BEGIN
        SELECT
            @since_offset = TRY_CONVERT(datetimeoffset(3), LTRIM(RTRIM(@since)));

        IF @since_offset IS NULL
        BEGIN
            INSERT
                #input_problems
            WITH
                (TABLOCK)
            (
                problem
            )
            VALUES
                (N'@since is not a time: give ISO 8601 with an offset, such as 2026-12-05T00:00:00Z.');
        END;
        ELSE
        IF NOT
        (
            RTRIM(@since) LIKE N'%Z'
         OR RTRIM(@since) LIKE N'%[+-][0-9][0-9]:[0-9][0-9]'
        )
        BEGIN
            SELECT
                @since_offset = NULL;

            INSERT
                #input_problems
            WITH
                (TABLOCK)
            (
                problem
            )
            VALUES
                (N'@since has no UTC offset, so it could be local time or UTC: add Z or an offset such as +01:00.');
        END;
        ELSE
        BEGIN
            SELECT
                @since_utc = CONVERT(datetime2(3), SWITCHOFFSET(@since_offset, '+00:00'));

            IF @since_utc > @now_utc
            BEGIN
                INSERT
                    #input_problems
                WITH
                    (TABLOCK)
                (
                    problem
                )
                VALUES
                    (N'@since is in the future.');
            END;

            IF @since_utc < DATEADD(DAY, 0 - @lookback_days, @now_utc)
            BEGIN
                INSERT
                    #input_problems
                WITH
                    (TABLOCK)
                (
                    problem
                )
                VALUES
                    (N'@since is more than ' + CONVERT(nvarchar(11), @lookback_days) + N' days ago, which is most likely a wrong date.');
            END;
        END;
    END;

    IF @output IS NULL
    OR @output NOT IN ('rows', 'json', 'none')
    BEGIN
        INSERT
            #input_problems
        WITH
            (TABLOCK)
        (
            problem
        )
        VALUES
            (N'@output must be rows, json or none.');
    END;

    /*
    The time zone of the server clock, for the local times in msdb
    */
    IF @server_time_zone IS NOT NULL
    BEGIN
        IF NOT EXISTS
        (
            SELECT
                1/0
            FROM sys.time_zone_info AS tz
            WHERE tz.name = @server_time_zone
        )
        BEGIN
            INSERT
                #input_problems
            WITH
                (TABLOCK)
            (
                problem
            )
            VALUES
                (N'@server_time_zone is not a name in sys.time_zone_info.');
        END;
        ELSE
        BEGIN
            SELECT
                @time_zone = @server_time_zone,
                @time_zone_source = N'@server_time_zone';
        END;
    END;
    ELSE
    IF CONVERT(integer, SERVERPROPERTY('ProductMajorVersion')) >= 16
    BEGIN
        /* CURRENT_TIMEZONE_ID() is new in SQL Server 2022, so an older server must not parse it */
        SET @sql = N'
SELECT
    @time_zone = CURRENT_TIMEZONE_ID();';

        EXECUTE sys.sp_executesql
            @sql,
            N'@time_zone sysname OUTPUT',
            @time_zone OUTPUT;

        SELECT
            @time_zone_source = N'CURRENT_TIMEZONE_ID()';
    END;

    IF @time_zone IS NOT NULL
    BEGIN
        SELECT
            @time_conversion =
                N'msdb run_date and run_time are server local time; converted to UTC with AT TIME ZONE ''' +
                @time_zone +
                N''' from ' +
                @time_zone_source +
                N'.';
    END;
    ELSE
    BEGIN
        SELECT
            @time_zone_source = N'the server clock now',
            @time_conversion =
                N'msdb run_date and run_time are server local time; converted to UTC with the offset of the server clock now (' +
                CONVERT(nvarchar(11), @fixed_offset_minutes) +
                N' minutes), so a daylight saving change inside the window moves them by an hour. Pass @server_time_zone to convert by zone.';
    END;

    /* The problems as a JSON array of strings, or NULL when there is none */
    SELECT
        @input_problems =
            N'[' +
            STUFF
            (
                (
                    SELECT
                        [text()] = N',"' + STRING_ESCAPE(ip.problem, 'json') + N'"'
                    FROM #input_problems AS ip
                    ORDER BY
                        ip.problem_id
                    FOR
                        XML
                        PATH(''),
                        TYPE
                ).value('.', 'nvarchar(max)'),
                1,
                1,
                N''
            ) +
            N']';

    /*
    Help section: one row for each parameter, and nothing is read
    */
    IF @help = 1
    BEGIN
        SELECT
            parameter = v.parameter,
            data_type = v.data_type,
            description = v.description
        FROM
        (
            VALUES
                (0, N'dbo.overnight_events_reader', N'version ' + @version + N', ' + CONVERT(nvarchar(10), @version_date, 23), N'Reads the deadlocks, the blocked process reports and the failed jobs since @since, and says for each part whether it could see the whole window. The README of the component is the contract.'),
                (1, N'@since', N'nvarchar(100)', N'The start of the window, ISO 8601 with Z or a UTC offset, such as 2026-12-05T00:00:00Z, at most 31 days ago. The window ends at the time of the read, as_of.'),
                (2, N'@server_time_zone', N'sysname', N'The time zone of the server clock, a name from sys.time_zone_info, for the local times in msdb. NULL reads it with CURRENT_TIMEZONE_ID() on SQL Server 2022, or takes the offset of the server clock now before that.'),
                (3, N'@output', N'varchar(10)', N'rows (the default) returns the parts and one result set for each part''s events, json returns the JSON document as one row, none returns no result set.'),
                (4, N'@result_json', N'nvarchar(max) OUTPUT', N'The JSON document, on every call but @help = 1.'),
                (5, N'@blocked_process_session', N'sysname', N'The Extended Events session to read the blocked process reports from. NULL takes the running session with an event file that has run the longest, and a session with no filter on the event before one with a filter.'),
                (6, N'@help', N'bit', N'1 returns these rows, reads nothing and leaves @result_json NULL.')
        ) AS v (sort_order, parameter, data_type, description)
        ORDER BY
            v.sort_order;

        SELECT
            @result_json = NULL;

        RETURN;
    END;

    SELECT
        @has_server_state = ISNULL(HAS_PERMS_BY_NAME(NULL, NULL, N'VIEW SERVER STATE'), 0);

    IF @input_problems IS NOT NULL
    BEGIN
        SELECT
            @dl_status = 'precondition',
            @dl_reason = N'not read: the input is not valid',
            @bp_status = 'precondition',
            @bp_reason = N'not read: the input is not valid',
            @fj_status = 'precondition',
            @fj_reason = N'not read: the input is not valid';
    END;

    /*
    Part 1: deadlocks from the event files of system_health.
    system_health keeps a few rolling files, so the oldest event it still holds
    is where its view of the window starts.
    */
    IF @dl_status IS NULL
    AND @has_server_state = 0
    BEGIN
        SELECT
            @dl_status = 'unavailable',
            @dl_reason = N'VIEW SERVER STATE is needed to read system_health, and this login does not have it.';
    END;

    IF @dl_status IS NULL
    BEGIN
        BEGIN TRY
            SELECT
                @sh_running = 1,
                @sh_session_time = s.create_time,
                @sh_dropped_events = s.dropped_event_count,
                @sh_dropped_buffers = s.dropped_buffer_count
            FROM sys.dm_xe_sessions AS s
            WHERE s.name = N'system_health';

            IF EXISTS
            (
                SELECT
                    1/0
                FROM sys.dm_xe_sessions AS s
                JOIN sys.dm_xe_session_events AS e
                  ON e.event_session_address = s.address
                WHERE s.name = N'system_health'
                AND   e.event_name = N'xml_deadlock_report'
            )
            BEGIN
                SELECT
                    @sh_captures = 1;
            END;

            SELECT
                @sh_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
            FROM sys.dm_xe_sessions AS s
            JOIN sys.dm_xe_session_targets AS t
              ON t.event_session_address = s.address
            WHERE s.name = N'system_health'
            AND   t.target_name = N'event_file';

            /* The current file is <name>_0_<number>.xel, and the rolled files share all but the number */
            IF CHARINDEX(N'_', REVERSE(@sh_file)) > 0
            BEGIN
                SELECT
                    @sh_pattern = LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_*.xel';

                /*
                The pattern also matches the files of another session whose file name
                starts with this prefix, such as system_health_0_x_0_<number>.xel
                (#644). Each read of the pattern keeps only the files named the prefix,
                _, a number and the extension of the current file, which are the files
                of this session, the current one and the rolled ones. The extension is
                taken from the current file, so a session that writes .XEL keeps its
                files under a case-sensitive server collation. sys.dm_xe_session_targets
                names only the current file, so it cannot list the rolled files. The
                prefix and the extension go into LIKE with [, _ and % taken as text.
                */
                SELECT
                    @sh_prefix_like =
                        REPLACE
                        (
                            REPLACE
                            (
                                REPLACE
                                (
                                    LEFT(@sh_file, LEN(@sh_file) - CHARINDEX(N'_', REVERSE(@sh_file))) + N'_',
                                    N'[',
                                    N'[[]'
                                ),
                                N'_',
                                N'[_]'
                            ),
                            N'%',
                            N'[%]'
                        );

                SELECT
                    @sh_extension_like =
                        REPLACE
                        (
                            REPLACE
                            (
                                REPLACE
                                (
                                    CASE
                                        WHEN CHARINDEX(N'.', REVERSE(@sh_file)) > 0
                                        THEN RIGHT(@sh_file, CHARINDEX(N'.', REVERSE(@sh_file)) - 1)
                                        ELSE N'xel'
                                    END,
                                    N'[',
                                    N'[[]'
                                ),
                                N'_',
                                N'[_]'
                            ),
                            N'%',
                            N'[%]'
                        );

                SELECT
                    @sh_own_like = @sh_prefix_like + N'[0-9]%.' + @sh_extension_like,
                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.' + @sh_extension_like;
            END;

            IF @sh_running = 0
            BEGIN
                SELECT
                    @dl_status = 'not_collected',
                    @dl_reason = N'system_health is not running, so deadlocks are not recorded. Start it with ALTER EVENT SESSION system_health ON SERVER STATE = START.';
            END;
            ELSE
            IF @sh_captures = 0
            BEGIN
                SELECT
                    @dl_status = 'not_collected',
                    @dl_reason = N'system_health runs but does not capture xml_deadlock_report.';
            END;
            ELSE
            IF @sh_pattern IS NULL
            BEGIN
                SELECT
                    @dl_status = 'not_collected',
                    @dl_reason = N'system_health has no event_file target, and this reader reads event files only.';
            END;
            ELSE
            BEGIN
                SELECT
                    @dl_source = N'system_health event files ' + @sh_pattern;

                /* The start of system_health, by the same UTC rule as the start of the blocked process session below */
                SELECT
                    @sh_started_utc =
                        CASE
                            WHEN @time_zone IS NOT NULL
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
                                                (DATEPART(TZOFFSET, @sh_session_time AT TIME ZONE @time_zone)),
                                                (DATEPART(TZOFFSET, DATEADD(HOUR, 1, @sh_session_time) AT TIME ZONE @time_zone))
                                        ) AS o (offset_minutes)
                                    ),
                                    @sh_session_time
                                )
                            ELSE DATEADD(MINUTE, 0 - @fixed_offset_minutes, @sh_session_time)
                        END;

                IF @sh_session_time > @sh_started_utc
                AND @sh_session_time <= @now_utc
                BEGIN
                    SELECT
                        @sh_started_utc = @sh_session_time;
                END;

                /*
                The file the session writes to now, before the oldest event is read.
                The events are read after it, and a roll of the files between the two
                reads would leave the oldest time judging files the events were not
                read from (#496). The file name is checked again after the events.
                */
                SELECT
                    @sh_file_before = @sh_file;

                /* One memory partition: the events of a file are in the order they were made (see the oldest time read below, #4) */
                SELECT
                    @sh_one_partition = 1
                FROM sys.server_event_sessions AS m
                WHERE m.name = N'system_health'
                AND   m.memory_partition_mode_desc = N'NONE';

                /*
                The oldest event is read from the first file that holds an event, not
                from every file (#629). Reading a column of every event of a
                full set of files cost several seconds of CPU on every call, whatever
                the window. The files are read in the order they were made, which is
                the number in each name, and a file is written after the file before
                it closed, so the oldest event is in the first file that has one. That
                order is observed on the builds tested, and the documentation of
                sys.fn_xe_file_target_read_file does not give one. An empty first file
                is skipped by the first row read.
                If that file is gone when it is read by its name (a cleanup job, or a
                roll), the read gives no row and no error, so the oldest time is read
                again over every file, as before #629, for this call.
                */
                SELECT TOP (1)
                    @sh_first_file = f.file_name
                FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
                WHERE f.file_name LIKE @sh_own_like
                AND   f.file_name NOT LIKE @sh_foreign_like;

                /*
                The oldest time is the minimum of the first file, and reading a column
                of every event of one file costs the CPU of decoding each event (#629).
                The first row of the file gives a time that the minimum can never
                exceed, so the minimum is taken over the events at or before it: the
                same value, since that row is among them and no event is older than the
                minimum. The filter is on timestamp_utc itself, so it is pushed into the
                file read, which cost a small part of the read of every event on the
                SQL Server 2025 build tested. On the SQL Server 2022 and 2019 builds
                tested the pushed bound is ignored and the read returns every event of
                the file, so the read costs what it did before and the fallback below is
                not reached. The value is still right on every build: the minimum of a
                set that holds every event at or before the first row is the oldest
                time, whatever the filter keeps. The CPU saving shows only where the
                pushed bound filters. A build where a pushed timestamp_utc filter
                returns no row (see the README) gives no row here, and the minimum is
                then read over the whole first file, as before. This filter is used for
                the oldest time only, where no row means a read of the whole file. The
                deadlock events are not read with it, because there no row would read
                as a quiet night.
                */
                /*
                On the SQL Server 2022 and 2019 builds tested the pushed bound above
                does not filter, so a first file of 300,000 events cost about 15
                seconds of CPU on every call (#4). A session with one memory partition
                (MEMORY_PARTITION_MODE = NONE, which is how system_health is made)
                appends its events to one chain of buffers, so its events are in the
                file in the order they were made, give or take the few events that
                race for a buffer slot. The oldest time is then the minimum of the
                first 1000 rows of the file, which the read stops after (a read of a
                TOP row count does not decode the rest of the file). A race that
                reorders events by more than 1000 rows can only make that minimum
                later than the oldest event, never earlier, the direction the
                coverage check already tolerates. A session with one partition for
                each CPU or node writes its partitions out one after the other, so a
                later buffer can hold older events: it keeps the minimum of the whole
                first file. The partition mode is read from the catalog view of the
                session, and a caller that cannot see that view (no row) takes the
                whole-file read as well. A first file that gives no row falls through
                to the reads below.
                */
                IF @sh_first_file IS NOT NULL
                BEGIN
                    IF @sh_one_partition = 1
                    BEGIN
                        SELECT
                            @sh_oldest = CONVERT(datetime2(3), MIN(p.timestamp_utc))
                        FROM
                        (
                            SELECT TOP (1000)
                                f.timestamp_utc
                            FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f
                        ) AS p;
                    END;

                    IF @sh_one_partition = 0
                    OR @sh_oldest IS NULL
                    BEGIN
                        SELECT TOP (1)
                            @sh_first_time = f.timestamp_utc
                        FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f;

                        SELECT
                            @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
                        FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f
                        WHERE f.timestamp_utc <= @sh_first_time;
                    END;

                    IF  @sh_oldest IS NULL
                    AND @sh_first_time IS NOT NULL
                    BEGIN
                        SELECT
                            @sh_oldest = CONVERT(datetime2(3), MIN(a.timestamp_utc))
                        FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS a;
                    END;

                    IF @sh_oldest IS NULL
                    BEGIN
                        SELECT
                            @sh_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc))
                        FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
                        WHERE f.file_name LIKE @sh_own_like
                        AND   f.file_name NOT LIKE @sh_foreign_like;
                    END;
                END;

                /*
                create_time is not a steady start (#722, #735). On the Linux build of
                the CI container it moves earlier as the tick count gains on the
                clock, by 0.8 s to 1.6 s and growing, and 7.5 s within 4.5 minutes in a
                run measured, so it can read a start from before the session ran, and
                a window with a hole after a restart reads as covered. Two later
                readings are never early. The first is create_time plus the gain of the
                tick count over the clock since the instance started: it is late by the
                gain before the session started. No zero gain was measured: the
                Windows test instance gained about -10.7 s, so there the start is
                create_time. The second is the time in
                the name of the file the session writes to now, a number after the last
                _ in 100 ns since 1601-01-01 UTC: a file is made after its session
                starts. After a roll by size the current file is hours newer than the
                start, so it is not the start by itself: the start is the later of
                create_time and the SMALLER of the two readings, which is the least late
                safe start. The later of with create_time guards a clock that jumped
                forward. A number that cannot be a time (after now, or before 2000) is
                not a reading. Limits: the tick gain reading is late for a session
                restarted after the instance started on a build that drifts, so it can
                make a window just after a restart not_collected, and a forward clock
                jump before a later tick gain can still read early.
                */
                /*
                The gain is read in UTC on both sides (#730): sqlserver_start_time is
                local time, so it is converted by the rule above for a local time (the
                smaller of the offsets at it and an hour after it) and compared with
                SYSUTCDATETIME(). Two local times would read an hour wrong after a
                daylight saving change since the instance started. With no zone name
                (before SQL Server 2022 and no @server_time_zone) only the offset of now
                is known, a change since the start cannot be seen, and the gain cannot
                be read safely: there is no gain, and the start is the later of
                create_time and the time in the name of the file written to now, which
                is never early and reads late after a roll.
                */
                IF @time_zone IS NOT NULL
                BEGIN
                    SELECT
                        @tick_gain_ms =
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
                                                    (DATEPART(TZOFFSET, i.sqlserver_start_time AT TIME ZONE @time_zone)),
                                                    (DATEPART(TZOFFSET, DATEADD(HOUR, 1, i.sqlserver_start_time) AT TIME ZONE @time_zone))
                                            ) AS o (offset_minutes)
                                        ),
                                        i.sqlserver_start_time
                                    ),
                                SYSUTCDATETIME()
                            )
                    FROM sys.dm_os_sys_info AS i;
                END;

                IF @time_zone IS NULL
                OR (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)
                BEGIN
                    IF @tick_gain_ms > 0
                    AND @tick_gain_ms < 2000000000
                    BEGIN
                        SELECT
                            @sh_cand_utc = DATEADD(MILLISECOND, CONVERT(integer, @tick_gain_ms), @sh_started_utc);
                    END;

                    SELECT
                        @sh_name_text =
                            CASE
                                WHEN CHARINDEX(N'_', REVERSE(@sh_file)) > 1
                                THEN RIGHT(@sh_file, CHARINDEX(N'_', REVERSE(@sh_file)) - 1)
                            END;

                    SELECT
                        @sh_name_text =
                            CASE
                                WHEN CHARINDEX(N'.', REVERSE(@sh_name_text)) > 0
                                THEN LEFT(@sh_name_text, LEN(@sh_name_text) - CHARINDEX(N'.', REVERSE(@sh_name_text)))
                                ELSE @sh_name_text
                            END;

                    IF LEN(@sh_name_text) BETWEEN 1 AND 18
                    AND @sh_name_text NOT LIKE N'%[^0-9]%'
                    AND TRY_CONVERT(bigint, @sh_name_text) >= @min_name_ticks
                    BEGIN
                        SELECT
                            @sh_name_ticks = CONVERT(bigint, @sh_name_text);

                        SELECT
                            @sh_name_utc =
                                DATEADD
                                (
                                    MILLISECOND,
                                    CONVERT(integer, (@sh_name_ticks % 864000000000) / 10000),
                                    DATEADD
                                    (
                                        DAY,
                                        CONVERT(integer, @sh_name_ticks / 864000000000),
                                        CONVERT(datetime2(3), N'16010101', 112)
                                    )
                                );

                        IF @sh_name_utc <= @now_utc
                        AND (@sh_cand_utc IS NULL OR @sh_name_utc < @sh_cand_utc)
                        BEGIN
                            SELECT
                                @sh_cand_utc = @sh_name_utc;
                        END;
                    END;

                    IF @sh_cand_utc > @sh_started_utc
                    BEGIN
                        SELECT
                            @sh_started_utc = @sh_cand_utc;
                    END;
                END;

                INSERT
                    #deadlocks
                WITH
                    (TABLOCK)
                (
                    event_time_utc,
                    event_text,
                    event_xml
                )
                /*
                The time filter compares a converted timestamp_utc, so it is not
                pushed into the file read: a pushed timestamp_utc >= filter can
                return no row at all, which reads as a quiet night.
                SQL Server can write a name with & into the event unescaped, so
                one event can be invalid XML: TRY_CONVERT keeps it as text, and
                one bad event does not hide the others.
                */
                SELECT
                    event_time_utc = CONVERT(datetime2(3), f.timestamp_utc),
                    event_text = CONVERT(nvarchar(max), f.event_data),
                    event_xml = TRY_CONVERT(xml, f.event_data)
                FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
                WHERE f.object_name = N'xml_deadlock_report'
                AND   f.file_name LIKE @sh_own_like
                AND   f.file_name NOT LIKE @sh_foreign_like
                AND   CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc;

                SELECT
                    @dl_count = ROWCOUNT_BIG();

                /*
                The session writes to a new file only when its files roll. The same
                file name as before the reads means no file was deleted between
                them, and the oldest time stands. A different or missing name reads
                the oldest time again, and the later of the two is the coverage:
                a file deleted after the events read only makes it later.
                */
                SELECT
                    @sh_file_after = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
                FROM sys.dm_xe_sessions AS s
                JOIN sys.dm_xe_session_targets AS t
                  ON t.event_session_address = s.address
                WHERE s.name = N'system_health'
                AND   t.target_name = N'event_file';

                IF @sh_file_before IS NULL
                OR @sh_file_after IS NULL
                OR @sh_file_before <> @sh_file_after
                BEGIN
                    SELECT
                        @sh_first_file = NULL,
                        @sh_first_time = NULL;

                    SELECT TOP (1)
                        @sh_first_file = f.file_name
                    FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
                    WHERE f.file_name LIKE @sh_own_like
                    AND   f.file_name NOT LIKE @sh_foreign_like;

                    /* The minimum is taken over the first rows of the file, or at or before its first row, as for the first read */
                    IF @sh_first_file IS NOT NULL
                    BEGIN
                        IF @sh_one_partition = 1
                        BEGIN
                            SELECT
                                @sh_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))
                            FROM
                            (
                                SELECT TOP (1000)
                                    x.timestamp_utc
                                FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS x
                            ) AS f;
                        END;

                        IF @sh_one_partition = 0
                        OR @sh_oldest_again IS NULL
                        BEGIN
                            SELECT TOP (1)
                                @sh_first_time = f.timestamp_utc
                            FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f;

                            SELECT
                                @sh_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))
                            FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f
                            WHERE f.timestamp_utc <= @sh_first_time;
                        END;

                        /* A pushed filter that gives no row on a build where it is blind: read the whole first file */
                        IF  @sh_oldest_again IS NULL
                        AND @sh_first_time IS NOT NULL
                        BEGIN
                            SELECT
                                @sh_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc))
                            FROM sys.fn_xe_file_target_read_file(@sh_first_file, NULL, NULL, NULL) AS f;
                        END;

                        /* A first file that went away gives no row: read over every file, as for the first read */
                        IF @sh_oldest_again IS NULL
                        BEGIN
                            SELECT
                                @sh_oldest_again = MIN(CONVERT(datetime2(3), f.timestamp_utc))
                            FROM sys.fn_xe_file_target_read_file(@sh_pattern, NULL, NULL, NULL) AS f
                            WHERE f.file_name LIKE @sh_own_like
                            AND   f.file_name NOT LIKE @sh_foreign_like;
                        END;
                    END;

                    IF @sh_oldest_again > @sh_oldest
                    OR (@sh_oldest IS NULL AND @sh_oldest_again IS NOT NULL)
                    BEGIN
                        SELECT
                            @sh_oldest = @sh_oldest_again;
                    END;
                END;

                SELECT
                    @dl_unparsed = COUNT_BIG(*)
                FROM #deadlocks AS d
                WHERE d.event_xml IS NULL;

                /*
                The window is covered only when the files keep an event from
                before @since and system_health ran all through it: a restart
                keeps the old files, so the oldest event can be before @since
                with a hole after the restart.
                */
                IF @sh_oldest IS NULL OR @sh_oldest > @since_utc
                BEGIN
                    SELECT
                        @dl_status = 'not_collected',
                        /* A restart after the oldest event leaves a hole from it, so the window is covered from the start, not from the oldest event (#123) */
                        @dl_covered_from =
                            CASE
                                WHEN @sh_started_utc > @sh_oldest
                                THEN @sh_started_utc
                                ELSE @sh_oldest
                            END,
                        @dl_reason =
                            N'system_health keeps events from ' +
                            ISNULL(REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') + N'+00:00', N'no time: its files hold no event') +
                            N' only, after @since, so deadlocks before then are not seen. ' +
                            CONVERT(nvarchar(20), @dl_count) +
                            N' deadlock(s) found after it.';

                    IF @sh_started_utc > @sh_oldest
                    BEGIN
                        SELECT
                            @dl_before_start = COUNT_BIG(*)
                        FROM #deadlocks AS d
                        WHERE d.event_time_utc < @sh_started_utc;

                        SELECT
                            @dl_reason +=
                                N' system_health started at ' +
                                REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                                N'+00:00, after that, so the window is covered only from then.';

                        /* As the branch below does: say how many of the deadlocks are from before the start (#123) */
                        IF @dl_before_start > 0
                        BEGIN
                            SELECT
                                @dl_reason +=
                                    N' ' +
                                    CONVERT(nvarchar(20), @dl_before_start) +
                                    N' of them are from before ' +
                                    REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                                    N'+00:00: they come from an earlier run of system_health, or the start reads late (see What it cannot catch).';
                        END;
                    END;
                END;
                ELSE
                IF @sh_started_utc > @since_utc
                BEGIN
                    SELECT
                        @dl_before_start = COUNT_BIG(*)
                    FROM #deadlocks AS d
                    WHERE d.event_time_utc < @sh_started_utc;

                    SELECT
                        @dl_status = 'not_collected',
                        @dl_covered_from = @sh_started_utc,
                        @dl_reason =
                            N'system_health started at ' +
                            REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                            N'+00:00, after @since, so the window is covered only from then, though its files keep events from ' +
                            REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') +
                            N'+00:00, from an earlier run, or the start reads late. The start is the later of create_time and the smaller of create_time plus the tick gain since the instance started and the time in the name of the file the session writes to. ' +
                            CONVERT(nvarchar(20), @dl_count) +
                            N' deadlock(s) found.';

                    /* Deadlocks from before the start come from the files of an earlier run of system_health, or the start reads late */
                    IF @dl_before_start > 0
                    BEGIN
                        SELECT
                            @dl_reason +=
                                N' ' +
                                CONVERT(nvarchar(20), @dl_before_start) +
                                N' of them are from before ' +
                                REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                                N'+00:00: they come from an earlier run of system_health, or the start reads late (see What it cannot catch).';
                    END;
                END;
                ELSE
                BEGIN
                    SELECT
                        @dl_status =
                            CASE
                                WHEN @dl_count > 0
                                THEN 'ok'
                                ELSE 'empty'
                            END,
                        @dl_covered_from = @since_utc,
                        @dl_reason =
                            CONVERT(nvarchar(20), @dl_count) +
                            N' deadlock(s) since @since. system_health holds events from ' +
                            REPLACE(CONVERT(varchar(23), @sh_oldest, 121), ' ', 'T') +
                            N'+00:00, so it covers the whole window.';
                END;

                /* The status follows coverage only, and the reason counts the events that are not valid XML */
                IF @dl_unparsed > 0
                BEGIN
                    SELECT
                        @dl_reason +=
                            N' ' +
                            CONVERT(nvarchar(20), @dl_unparsed) +
                            N' of them are not valid XML, so they are listed with the event text in deadlock_graph and NULL counts.';
                END;

                /*
                Events the session dropped never reach its files (#496 item 2). The
                counters run from the start of the session, so they cannot place a
                drop in the window: they are named, and the status does not change.
                */
                IF @sh_dropped_events > 0
                OR @sh_dropped_buffers > 0
                BEGIN
                    SELECT
                        @dl_source +=
                            N', dropped events ' +
                            CONVERT(nvarchar(20), @sh_dropped_events) +
                            N', dropped buffers ' +
                            CONVERT(nvarchar(20), @sh_dropped_buffers) +
                            N' since the session started at ' +
                            REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                            N'+00:00',
                        @dl_reason +=
                            N' system_health dropped ' +
                            CONVERT(nvarchar(20), @sh_dropped_events) +
                            N' event(s) and ' +
                            CONVERT(nvarchar(20), @sh_dropped_buffers) +
                            N' buffer(s) since it started at ' +
                            REPLACE(CONVERT(varchar(23), @sh_started_utc, 121), ' ', 'T') +
                            N'+00:00. The counters cannot place a drop in the window, so a deadlock in a dropped buffer may be missing.';
                END;
            END;
        END TRY
        BEGIN CATCH
            SELECT
                @dl_status =
                    CASE
                        WHEN ERROR_NUMBER() IN (229, 230, 262, 297, 300, 916)
                        THEN 'unavailable'
                        ELSE 'error'
                    END,
                @dl_reason =
                    N'could not read system_health: error ' +
                    CONVERT(nvarchar(11), ERROR_NUMBER()) +
                    N': ' +
                    ERROR_MESSAGE();
        END CATCH;
    END;

    /*
    Part 2: blocked process reports. system_health does not capture them. The
    server makes them only when blocked process threshold (s) is above 0, and
    only a running session that captures sqlserver.blocked_process_report keeps
    them.
    */
    SELECT
        @bp_threshold = CONVERT(integer, c.value_in_use)
    FROM sys.configurations AS c
    WHERE c.name = N'blocked process threshold (s)';

    IF @bp_status IS NULL
    AND ISNULL(@bp_threshold, 0) = 0
    BEGIN
        SELECT
            @bp_status = 'not_collected',
            @bp_reason = N'the server option blocked process threshold (s) is 0, so the server makes no blocked process reports. Set it, for example to 5 seconds, and run a session that captures sqlserver.blocked_process_report.';
    END;

    IF @bp_status IS NULL
    AND @has_server_state = 0
    BEGIN
        SELECT
            @bp_status = 'unavailable',
            @bp_reason = N'VIEW SERVER STATE is needed to see the Extended Events sessions, and this login does not have it.';
    END;

    IF @bp_status IS NULL
    BEGIN
        BEGIN TRY
            /*
            The session named in @blocked_process_session, or else the running
            session with an event file that has run the longest, among those
            with no filter on the event before any with one. event_predicate is
            NULL when the session captures every report.
            */
            SELECT TOP (1)
                @bp_session = s.name,
                @bp_session_time = s.create_time,
                @bp_dropped_events = s.dropped_event_count,
                @bp_dropped_buffers = s.dropped_buffer_count,
                @bp_filter = e.event_predicate,
                @bp_file = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
            FROM sys.dm_xe_sessions AS s
            JOIN sys.dm_xe_session_events AS e
              ON e.event_session_address = s.address
            JOIN sys.dm_xe_session_targets AS t
              ON t.event_session_address = s.address
            WHERE e.event_name = N'blocked_process_report'
            AND   t.target_name = N'event_file'
            AND   (@blocked_process_session IS NULL OR s.name = @blocked_process_session)
            ORDER BY
                CASE
                    WHEN e.event_predicate IS NULL
                    THEN 0
                    ELSE 1
                END,
                s.create_time,
                s.name;

            SELECT
                @bp_other_sessions = COUNT_BIG(*)
            FROM sys.dm_xe_sessions AS s
            JOIN sys.dm_xe_session_events AS e
              ON e.event_session_address = s.address
            WHERE e.event_name = N'blocked_process_report'
            AND   (@blocked_process_session IS NULL OR s.name = @blocked_process_session);

            IF CHARINDEX(N'_', REVERSE(@bp_file)) > 0
            BEGIN
                SELECT
                    @bp_pattern = LEFT(@bp_file, LEN(@bp_file) - CHARINDEX(N'_', REVERSE(@bp_file))) + N'_*.xel';

                /* Only the files of this session, as for system_health (#644) */
                SELECT
                    @bp_prefix_like =
                        REPLACE
                        (
                            REPLACE
                            (
                                REPLACE
                                (
                                    LEFT(@bp_file, LEN(@bp_file) - CHARINDEX(N'_', REVERSE(@bp_file))) + N'_',
                                    N'[',
                                    N'[[]'
                                ),
                                N'_',
                                N'[_]'
                            ),
                            N'%',
                            N'[%]'
                        );

                SELECT
                    @bp_extension_like =
                        REPLACE
                        (
                            REPLACE
                            (
                                REPLACE
                                (
                                    CASE
                                        WHEN CHARINDEX(N'.', REVERSE(@bp_file)) > 0
                                        THEN RIGHT(@bp_file, CHARINDEX(N'.', REVERSE(@bp_file)) - 1)
                                        ELSE N'xel'
                                    END,
                                    N'[',
                                    N'[[]'
                                ),
                                N'_',
                                N'[_]'
                            ),
                            N'%',
                            N'[%]'
                        );

                SELECT
                    @bp_own_like = @bp_prefix_like + N'[0-9]%.' + @bp_extension_like,
                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.' + @bp_extension_like;
            END;

            IF @bp_session IS NULL
            AND @bp_other_sessions = 0
            BEGIN
                SELECT
                    @bp_status = 'not_collected',
                    @bp_reason =
                        CASE
                            WHEN @blocked_process_session IS NOT NULL
                            THEN N'blocked process threshold (s) is ' + CONVERT(nvarchar(11), @bp_threshold) + N', but session ' + @blocked_process_session + N', named in @blocked_process_session, is not running or does not capture sqlserver.blocked_process_report.'
                            ELSE N'blocked process threshold (s) is ' + CONVERT(nvarchar(11), @bp_threshold) + N', but no running Extended Events session captures sqlserver.blocked_process_report, so the reports are lost.'
                        END;
            END;
            ELSE
            IF @bp_pattern IS NULL
            BEGIN
                SELECT
                    @bp_status = 'not_collected',
                    @bp_reason =
                        CASE
                            WHEN @blocked_process_session IS NOT NULL
                            THEN N'session ' + @blocked_process_session + N' captures sqlserver.blocked_process_report, but it has no event_file target, and this reader reads event files only.'
                            ELSE N'a running session captures sqlserver.blocked_process_report, but none has an event_file target, and this reader reads event files only.'
                        END;
            END;
            ELSE
            BEGIN
                /*
                sys.dm_xe_sessions does not say whether create_time is UTC or local
                time, so the later of the two readings is the start of coverage.
                A reading after now cannot be the start: east of UTC, a local
                create_time read as UTC is in the future, so the reading converted
                from local time stays.
                With a time zone, the conversion uses the smaller of the offsets at
                create_time and an hour after it. In the hour that the clock repeats
                in autumn, AT TIME ZONE takes the earlier offset, which reads a start
                in the second pass an hour early; the smaller offset reads the second
                pass, so a start in the first pass reads late and none reads early.
                */
                SELECT
                    @bp_started_utc =
                        CASE
                            WHEN @time_zone IS NOT NULL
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
                                                (DATEPART(TZOFFSET, @bp_session_time AT TIME ZONE @time_zone)),
                                                (DATEPART(TZOFFSET, DATEADD(HOUR, 1, @bp_session_time) AT TIME ZONE @time_zone))
                                        ) AS o (offset_minutes)
                                    ),
                                    @bp_session_time
                                )
                            ELSE DATEADD(MINUTE, 0 - @fixed_offset_minutes, @bp_session_time)
                        END;

                IF @bp_session_time > @bp_started_utc
                AND @bp_session_time <= @now_utc
                BEGIN
                    SELECT
                        @bp_started_utc = @bp_session_time;
                END;

                SELECT
                    @bp_source =
                        N'session ' +
                        @bp_session +
                        N', event files ' +
                        @bp_pattern +
                        CASE
                            WHEN @bp_filter IS NOT NULL
                            THEN N', filter on sqlserver.blocked_process_report: ' + @bp_filter
                            ELSE N''
                        END;

                /*
                The files roll too: the oldest event they still keep, how many
                files hold events, and how many files the session keeps
                */
                SELECT
                    @bp_file_before = @bp_file;

                /*
                The start of the session by the same rule as for system_health
                (#735): the later of create_time and the smaller of create_time plus
                the gain of the tick count over the clock since the instance started
                and the time in the name of the file the session writes to now. The
                session is named by the user and a restart is theirs to make, so the
                rule is not limited to system_health.
                */
                /*
                The gain is read in UTC on both sides (#730): sqlserver_start_time is
                local time, so it is converted by the rule above for a local time (the
                smaller of the offsets at it and an hour after it) and compared with
                SYSUTCDATETIME(). Two local times would read an hour wrong after a
                daylight saving change since the instance started. With no zone name
                (before SQL Server 2022 and no @server_time_zone) only the offset of now
                is known, a change since the start cannot be seen, and the gain cannot
                be read safely: there is no gain, and the start is the later of
                create_time and the time in the name of the file written to now, which
                is never early and reads late after a roll.
                */
                IF @time_zone IS NOT NULL
                BEGIN
                    SELECT
                        @tick_gain_ms =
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
                                                    (DATEPART(TZOFFSET, i.sqlserver_start_time AT TIME ZONE @time_zone)),
                                                    (DATEPART(TZOFFSET, DATEADD(HOUR, 1, i.sqlserver_start_time) AT TIME ZONE @time_zone))
                                            ) AS o (offset_minutes)
                                        ),
                                        i.sqlserver_start_time
                                    ),
                                SYSUTCDATETIME()
                            )
                    FROM sys.dm_os_sys_info AS i;
                END;

                IF @time_zone IS NULL
                OR (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)
                BEGIN
                    IF @tick_gain_ms > 0
                    AND @tick_gain_ms < 2000000000
                    BEGIN
                        SELECT
                            @bp_cand_utc = DATEADD(MILLISECOND, CONVERT(integer, @tick_gain_ms), @bp_started_utc);
                    END;

                    SELECT
                        @bp_name_text =
                            CASE
                                WHEN CHARINDEX(N'_', REVERSE(@bp_file)) > 1
                                THEN RIGHT(@bp_file, CHARINDEX(N'_', REVERSE(@bp_file)) - 1)
                            END;

                    SELECT
                        @bp_name_text =
                            CASE
                                WHEN CHARINDEX(N'.', REVERSE(@bp_name_text)) > 0
                                THEN LEFT(@bp_name_text, LEN(@bp_name_text) - CHARINDEX(N'.', REVERSE(@bp_name_text)))
                                ELSE @bp_name_text
                            END;

                    IF LEN(@bp_name_text) BETWEEN 1 AND 18
                    AND @bp_name_text NOT LIKE N'%[^0-9]%'
                    AND TRY_CONVERT(bigint, @bp_name_text) >= @min_name_ticks
                    BEGIN
                        SELECT
                            @bp_name_ticks = CONVERT(bigint, @bp_name_text);

                        SELECT
                            @bp_name_utc =
                                DATEADD
                                (
                                    MILLISECOND,
                                    CONVERT(integer, (@bp_name_ticks % 864000000000) / 10000),
                                    DATEADD
                                    (
                                        DAY,
                                        CONVERT(integer, @bp_name_ticks / 864000000000),
                                        CONVERT(datetime2(3), N'16010101', 112)
                                    )
                                );

                        IF @bp_name_utc <= @now_utc
                        AND (@bp_cand_utc IS NULL OR @bp_name_utc < @bp_cand_utc)
                        BEGIN
                            SELECT
                                @bp_cand_utc = @bp_name_utc;
                        END;
                    END;

                    IF @bp_cand_utc > @bp_started_utc
                    BEGIN
                        SELECT
                            @bp_started_utc = @bp_cand_utc;
                    END;
                END;

                SELECT
                    @bp_oldest = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
                    @bp_files = COUNT_BIG(DISTINCT f.file_name)
                FROM sys.fn_xe_file_target_read_file(@bp_pattern, NULL, NULL, NULL) AS f
                WHERE f.file_name LIKE @bp_own_like
                AND   f.file_name NOT LIKE @bp_foreign_like;

                SELECT
                    @bp_max_files = CONVERT(bigint, sf.value)
                FROM sys.server_event_sessions AS ses
                JOIN sys.server_event_session_targets AS st
                  ON st.event_session_id = ses.event_session_id
                JOIN sys.server_event_session_fields AS sf
                  ON  sf.event_session_id = st.event_session_id
                  AND sf.object_id = st.target_id
                WHERE ses.name = @bp_session
                AND   st.name = N'event_file'
                AND   sf.name = N'max_rollover_files';

                /* A session that does not set max_rollover_files keeps 5 */
                SELECT
                    @bp_max_files = ISNULL(@bp_max_files, 5);

                /* The time filter compares a converted timestamp_utc, and an event that is not valid XML keeps its text, as for the deadlocks */
                INSERT
                    #blocked
                WITH
                    (TABLOCK)
                (
                    event_time_utc,
                    event_text,
                    event_xml
                )
                SELECT
                    event_time_utc = CONVERT(datetime2(3), f.timestamp_utc),
                    event_text = CONVERT(nvarchar(max), f.event_data),
                    event_xml = TRY_CONVERT(xml, f.event_data)
                FROM sys.fn_xe_file_target_read_file(@bp_pattern, NULL, NULL, NULL) AS f
                WHERE f.object_name = N'blocked_process_report'
                AND   f.file_name LIKE @bp_own_like
                AND   f.file_name NOT LIKE @bp_foreign_like
                AND   CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc;

                SELECT
                    @bp_count = ROWCOUNT_BIG();

                /* The same check as for the deadlocks (#496): a roll between the two reads reads the oldest time and the file count again */
                SELECT
                    @bp_file_after = CONVERT(xml, t.target_data).value('(EventFileTarget/File/@name)[1]', 'nvarchar(400)')
                FROM sys.dm_xe_sessions AS s
                JOIN sys.dm_xe_session_targets AS t
                  ON t.event_session_address = s.address
                WHERE s.name = @bp_session
                AND   t.target_name = N'event_file';

                IF @bp_file_before IS NULL
                OR @bp_file_after IS NULL
                OR @bp_file_before <> @bp_file_after
                BEGIN
                    SELECT
                        @bp_oldest_again = CONVERT(datetime2(3), MIN(f.timestamp_utc)),
                        @bp_files_again = COUNT_BIG(DISTINCT f.file_name)
                    FROM sys.fn_xe_file_target_read_file(@bp_pattern, NULL, NULL, NULL) AS f
                    WHERE f.file_name LIKE @bp_own_like
                    AND   f.file_name NOT LIKE @bp_foreign_like;

                    IF @bp_oldest_again > @bp_oldest
                    OR (@bp_oldest IS NULL AND @bp_oldest_again IS NOT NULL)
                    BEGIN
                        SELECT
                            @bp_oldest = @bp_oldest_again,
                            @bp_files = @bp_files_again;
                    END;
                END;

                SELECT
                    @bp_unparsed = COUNT_BIG(*)
                FROM #blocked AS b
                WHERE b.event_xml IS NULL;

                IF @bp_started_utc > @since_utc
                BEGIN
                    SELECT
                        @bp_status = 'not_collected',
                        @bp_covered_from = @bp_started_utc,
                        @bp_reason =
                            N'session ' +
                            @bp_session +
                            N' started no later than ' +
                            REPLACE(CONVERT(varchar(23), @bp_started_utc, 121), ' ', 'T') +
                            N'+00:00, after @since, so it cannot show the window before then (the start reads late after a restart of the session or a roll of its files, see What it cannot catch). ';
                END;

                /*
                The files are at the session's limit and keep nothing from before
                @since, so the oldest ones rolled away inside the window
                */
                IF @bp_max_files > 0
                AND @bp_files >= @bp_max_files
                AND @bp_oldest > @since_utc
                BEGIN
                    SELECT
                        @bp_status = 'not_collected',
                        @bp_covered_from =
                            CASE
                                WHEN @bp_covered_from > @bp_oldest
                                THEN @bp_covered_from
                                ELSE @bp_oldest
                            END,
                        @bp_reason =
                            ISNULL(@bp_reason, N'') +
                            N'The files of session ' +
                            @bp_session +
                            N' have rolled: its max_rollover_files is ' +
                            CONVERT(nvarchar(20), @bp_max_files) +
                            N', ' +
                            CONVERT(nvarchar(20), @bp_files) +
                            N' file(s) hold events, and the oldest kept event is from ' +
                            REPLACE(CONVERT(varchar(23), @bp_oldest, 121), ' ', 'T') +
                            N'+00:00, after @since, so the reports before then are lost. ';
                END;

                /*
                A filter on the event drops every report it does not match before
                the report reaches the files, so the files cannot show that the
                window had no other blocking, and no part of the window is covered
                */
                IF @bp_filter IS NOT NULL
                BEGIN
                    SELECT
                        @bp_status = 'not_collected',
                        @bp_covered_from = NULL,
                        @bp_reason =
                            ISNULL(@bp_reason, N'') +
                            N'Session ' +
                            @bp_session +
                            N' captures sqlserver.blocked_process_report only where its filter holds, so the reports that the filter drops are not in its files. The filter: ' +
                            @bp_filter +
                            N' ';
                END;

                IF @bp_status = 'not_collected'
                BEGIN
                    SELECT
                        @bp_before_start = COUNT_BIG(*)
                    FROM #blocked AS b
                    WHERE b.event_time_utc < @bp_covered_from;

                    SELECT
                        @bp_reason +=
                            CONVERT(nvarchar(20), @bp_count) +
                            N' report(s) found.';

                    /* Reports from before the start come from the files of an earlier run of the session, or the start reads late */
                    IF @bp_before_start > 0
                    BEGIN
                        SELECT
                            @bp_reason +=
                                N' ' +
                                CONVERT(nvarchar(20), @bp_before_start) +
                                N' of them are from before ' +
                                REPLACE(CONVERT(varchar(23), @bp_covered_from, 121), ' ', 'T') +
                                N'+00:00: they come from an earlier run of the session, or the start reads late (see What it cannot catch).';
                    END;
                END;
                ELSE
                BEGIN
                    SELECT
                        @bp_status =
                            CASE
                                WHEN @bp_count > 0
                                THEN 'ok'
                                ELSE 'empty'
                            END,
                        @bp_covered_from = @since_utc,
                        @bp_reason =
                            CONVERT(nvarchar(20), @bp_count) +
                            N' report(s) since @since from session ' +
                            @bp_session +
                            N', which runs with blocked process threshold (s) at ' +
                            CONVERT(nvarchar(11), @bp_threshold) +
                            N'.';
                END;

                /* The status follows coverage only, and the reason counts the events that are not valid XML */
                IF @bp_unparsed > 0
                BEGIN
                    SELECT
                        @bp_reason +=
                            N' ' +
                            CONVERT(nvarchar(20), @bp_unparsed) +
                            N' of them are not valid XML, so they are listed with the event text in report and NULL in the fields read from it.';
                END;

                /* Events the session dropped, named and not judged, as for system_health (#496 item 2) */
                IF @bp_dropped_events > 0
                OR @bp_dropped_buffers > 0
                BEGIN
                    SELECT
                        @bp_source +=
                            N', dropped events ' +
                            CONVERT(nvarchar(20), @bp_dropped_events) +
                            N', dropped buffers ' +
                            CONVERT(nvarchar(20), @bp_dropped_buffers) +
                            N' since the session started at ' +
                            REPLACE(CONVERT(varchar(23), @bp_started_utc, 121), ' ', 'T') +
                            N'+00:00',
                        @bp_reason +=
                            N' Session ' +
                            @bp_session +
                            N' dropped ' +
                            CONVERT(nvarchar(20), @bp_dropped_events) +
                            N' event(s) and ' +
                            CONVERT(nvarchar(20), @bp_dropped_buffers) +
                            N' buffer(s) since it started at ' +
                            REPLACE(CONVERT(varchar(23), @bp_started_utc, 121), ' ', 'T') +
                            N'+00:00. The counters cannot place a drop in the window, so a report in a dropped buffer may be missing.';
                END;
            END;
        END TRY
        BEGIN CATCH
            SELECT
                @bp_status =
                    CASE
                        WHEN ERROR_NUMBER() IN (229, 230, 262, 297, 300, 916)
                        THEN 'unavailable'
                        ELSE 'error'
                    END,
                @bp_reason =
                    N'could not read the blocked process reports: error ' +
                    CONVERT(nvarchar(11), ERROR_NUMBER()) +
                    N': ' +
                    ERROR_MESSAGE();
        END CATCH;
    END;

    /*
    Part 3: failed jobs from msdb. A job's outcome is its step_id 0 row. A step
    can fail while the job reports success, when the step goes on to the next
    step on failure, so failed steps are read too.
    */
    IF @fj_status IS NULL
    BEGIN
        IF @has_server_state = 0
        BEGIN
            SELECT
                @fj_missing += N'VIEW SERVER STATE (to see whether SQL Server Agent runs), ';
        END;

        IF ISNULL(HAS_PERMS_BY_NAME(N'msdb.dbo.sysjobs', N'OBJECT', N'SELECT'), 0) = 0
        BEGIN
            SELECT
                @fj_missing += N'SELECT on msdb.dbo.sysjobs, ';
        END;

        IF ISNULL(HAS_PERMS_BY_NAME(N'msdb.dbo.sysjobhistory', N'OBJECT', N'SELECT'), 0) = 0
        BEGIN
            SELECT
                @fj_missing += N'SELECT on msdb.dbo.sysjobhistory, ';
        END;

        IF @fj_missing <> N''
        BEGIN
            SELECT
                @fj_status = 'unavailable',
                @fj_reason = N'this login lacks ' + LEFT(@fj_missing, LEN(@fj_missing) - 1) + N'.';
        END;
    END;

    IF @fj_status IS NULL
    BEGIN
        BEGIN TRY
            /* The state of SQL Server Agent, and the view that gave it */
            SELECT
                @agent_status = s.status_desc,
                @agent_status_from = N'sys.dm_server_services',
                @agent_started_utc = CONVERT(datetime2(3), SWITCHOFFSET(s.last_startup_time, '+00:00')),
                @agent_started_from =
                    CASE
                        WHEN s.last_startup_time IS NOT NULL
                        THEN N'last_startup_time in sys.dm_server_services'
                    END
            FROM sys.dm_server_services AS s
            WHERE s.servicename LIKE N'SQL Server Agent%';

            IF @agent_status IS NULL
            AND EXISTS
            (
                SELECT
                    1/0
                FROM sys.dm_exec_sessions AS es
                WHERE es.program_name LIKE N'SQLAgent - %'
            )
            BEGIN
                SELECT
                    @agent_status = N'Running',
                    @agent_status_from = N'its sessions in sys.dm_exec_sessions';
            END;

            /*
            No start time, for any reason: the first login of a SQLAgent session,
            which is server local time and is converted like the msdb times, and
            never before SQL Server itself started
            */
            IF @agent_started_utc IS NULL
            BEGIN
                SELECT
                    @agent_login_local = MIN(es.login_time)
                FROM sys.dm_exec_sessions AS es
                WHERE es.program_name LIKE N'SQLAgent - %';

                SELECT
                    @server_start_local = i.sqlserver_start_time
                FROM sys.dm_os_sys_info AS i;

                IF @agent_login_local < @server_start_local
                BEGIN
                    SELECT
                        @agent_login_local = @server_start_local;
                END;
            END;

            SELECT
                @fj_source =
                    N'msdb.dbo.sysjobs and msdb.dbo.sysjobhistory, SQL Server Agent state from ' +
                    ISNULL(@agent_status_from, N'neither sys.dm_server_services nor sys.dm_exec_sessions, which show no Agent');

            INSERT
                #jobs
            WITH
                (TABLOCK)
            (
                job_id,
                job_name,
                created_local
            )
            SELECT
                job_id = j.job_id,
                job_name = j.name,
                created_local = CONVERT(datetime2(3), j.date_created)
            FROM msdb.dbo.sysjobs AS j;

            INSERT
                #job_history
            WITH
                (TABLOCK)
            (
                instance_id,
                job_id,
                step_id,
                step_name,
                run_status,
                start_local,
                duration_seconds,
                message
            )
            /*
            Only the rows that can reach the window are kept, and the oldest row of
            each job (#4). The conversion below turns only those rows into UTC and
            no filter after it lets any other row into the output. A row that is not
            kept is not in the output, but it can still change one: in a history that
            is out of order (a server clock set back by more than a day), a stale row
            written between a failed step and its outcome row stops the chain on a
            read of every row, and does not stop it here, so the step gets the
            outcome of its own run. Every statement that reads this
            table read all of msdb history for a call with a window of minutes. A row
            is kept by the test of the #local_times insert below: its raw local end,
            its start plus run_duration, is no earlier than @since less 26 hours. The
            oldest row of a job is the row with the smallest run_date and run_time,
            which is the smallest start for a valid run_time (below 240000), and the
            rows that tie with it are kept too. Finding that row for each job is a
            second scan of msdb.dbo.sysjobhistory, so the reads of the table double
            (3,473 to 6,946 logical reads at 200,000 seeded rows on a lab SQL Server
            2022 build), while the CPU of the call falls, because the statements
            after this one run over the kept rows only.
            */
            SELECT
                instance_id = h.instance_id,
                job_id = h.job_id,
                step_id = h.step_id,
                step_name = h.step_name,
                run_status = h.run_status,
                start_local = x.start_local,
                duration_seconds = x.duration_seconds,
                message = h.message
            FROM msdb.dbo.sysjobhistory AS h
            CROSS APPLY
            (
                SELECT
                    start_local =
                        DATEADD
                        (
                            SECOND,
                            (h.run_time / 10000) * 3600 + (h.run_time / 100 % 100) * 60 + h.run_time % 100,
                            CONVERT(datetime2(3), CONVERT(char(8), h.run_date), 112)
                        ),
                    duration_seconds =
                        CONVERT(bigint, h.run_duration / 10000) * 3600 + (h.run_duration / 100 % 100) * 60 + h.run_duration % 100
            ) AS x
            LEFT JOIN
            (
                SELECT
                    job_id = o.job_id,
                    oldest_key = MIN(CONVERT(bigint, o.run_date) * 1000000 + o.run_time)
                FROM msdb.dbo.sysjobhistory AS o
                WHERE o.run_date > 0
                GROUP BY
                    o.job_id
            ) AS o
              ON o.job_id = h.job_id
            WHERE h.run_date > 0
            AND
            (
                DATEADD(SECOND, x.duration_seconds, x.start_local) >= DATEADD(HOUR, -26, @since_utc)
             OR CONVERT(bigint, h.run_date) * 1000000 + h.run_time = o.oldest_key
            )
            /* a parallel plan of this scan costs more CPU than a serial one and gains no elapsed time (#4) */
            OPTION
            (
                MAXDOP 1
            );

            /*
            msdb times are server local time: convert them to UTC here, and only here,
            with the rules of AT TIME ZONE plus one it lacks. A local time in the hour
            that repeats when daylight saving ends names two instants, and AT TIME
            ZONE gives it the first, which reads a time in the second pass an hour
            early. So the candidates are the offset at the local time and the offset an
            hour after it, and a candidate counts only when its instant, turned back
            into local time, gives the local time again. A local time that happens once
            has one instant. A local time that never happens (the hour that daylight
            saving skips) has no instant, and is read the way AT TIME ZONE reads it.
            An instant after @now_utc has not happened, so a history row reads as
            the later instant only when that instant plus the run's duration is not
            after @now_utc: a row is written when its run ends, so a run that would
            end after now can only be the first pass. Otherwise it reads as its first
            pass. A row that reads as the later instant is in every window that
            either instant falls in and never in none, because the filters below have
            no upper bound. start_ambiguous marks it (#489).

            Only the local times that can reach the window are converted, because
            every conversion costs several AT TIME ZONE calls and msdb can hold a
            hundred thousand rows or more. A row can reach the window when its raw
            local end, its start plus run_duration, is no earlier than @since less 26
            hours: local time is UTC plus an offset of at most 14 hours or at least
            minus 12, so a row ending earlier ended before @since by any offset.
            12 hours is the need: a row that ends at @since in UTC has a raw local end
            at most 12 hours before @since, in the zone 12 hours behind UTC. The other
            14 hours are slack, which costs only rows kept. 26 is the sum of the two
            offsets, so it holds for every zone without a choice of zone, and a change
            of it by minutes changes no output. The
            oldest row of each job is converted too, for the coverage check below.
            A row that is not converted has no UTC time, and no filter below lets it
            into the output.
            */
            INSERT
                #local_times
            WITH
                (TABLOCK)
            (
                local_time
            )
            SELECT
                local_time = @agent_login_local
            WHERE @agent_login_local IS NOT NULL
            UNION
            SELECT
                local_time = j.created_local
            FROM #jobs AS j
            UNION
            SELECT
                local_time = h.start_local
            FROM
            (
                SELECT
                    start_local = h.start_local,
                    end_local = DATEADD(SECOND, h.duration_seconds, h.start_local),
                    job_oldest_local = MIN(h.start_local) OVER (PARTITION BY h.job_id)
                FROM #job_history AS h
            ) AS h
            WHERE h.end_local >= DATEADD(HOUR, -26, @since_utc)
            OR    h.start_local = h.job_oldest_local;

            IF @time_zone IS NULL
            BEGIN
                UPDATE
                    t
                SET
                    t.utc_first = DATEADD(MINUTE, 0 - @fixed_offset_minutes, t.local_time),
                    t.utc_last = DATEADD(MINUTE, 0 - @fixed_offset_minutes, t.local_time)
                FROM #local_times AS t;
            END;
            ELSE
            BEGIN
                UPDATE
                    t
                SET
                    t.utc_first =
                        CASE
                            WHEN c.first_utc IS NOT NULL
                            THEN c.first_utc
                            ELSE CONVERT(datetime2(3), SWITCHOFFSET(t.local_time AT TIME ZONE @time_zone, '+00:00'))
                        END,
                    t.utc_last =
                        CASE
                            WHEN c.last_utc IS NOT NULL
                            THEN c.last_utc
                            ELSE CONVERT(datetime2(3), SWITCHOFFSET(t.local_time AT TIME ZONE @time_zone, '+00:00'))
                        END
                FROM #local_times AS t
                CROSS APPLY
                (
                    SELECT
                        first_utc = MIN(v.candidate_utc),
                        last_utc = MAX(v.candidate_utc)
                    FROM
                    (
                        VALUES
                            (DATEADD(MINUTE, 0 - DATEPART(TZOFFSET, t.local_time AT TIME ZONE @time_zone), t.local_time)),
                            (DATEADD(MINUTE, 0 - DATEPART(TZOFFSET, DATEADD(HOUR, 1, t.local_time) AT TIME ZONE @time_zone), t.local_time))
                    ) AS v (candidate_utc)
                    WHERE CONVERT(datetime2(3), (v.candidate_utc AT TIME ZONE N'UTC') AT TIME ZONE @time_zone) = t.local_time
                ) AS c;
            END;

            UPDATE
                t
            SET
                t.ambiguous =
                    CONVERT
                    (
                        bit,
                        CASE
                            WHEN t.utc_first < t.utc_last
                            THEN 1
                            ELSE 0
                        END
                    )
            FROM #local_times AS t;

            IF @agent_login_local IS NOT NULL
            BEGIN
                /*
                A login in the hour that repeats when daylight saving ends reads
                as the later of its two instants: a start that reads late never
                covers a window that Agent was down in (#489)
                */
                SELECT
                    @agent_started_utc =
                        CASE
                            WHEN t.utc_last <= @now_utc
                            THEN t.utc_last
                            ELSE t.utc_first
                        END,
                    @agent_started_from = N'the first login of a SQLAgent session in sys.dm_exec_sessions, not before sqlserver_start_time'
                FROM #local_times AS t
                WHERE t.local_time = @agent_login_local;
            END;

            UPDATE
                h
            SET
                h.start_utc =
                    CASE
                        WHEN t.ambiguous = 1
                        AND  DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc
                        THEN t.utc_last
                        ELSE t.utc_first
                    END,
                h.start_utc_first = t.utc_first,
                h.start_ambiguous =
                    CONVERT
                    (
                        bit,
                        CASE
                            WHEN t.ambiguous = 1
                            AND  DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc
                            THEN 1
                            ELSE 0
                        END
                    )
            FROM #job_history AS h
            JOIN #local_times AS t
              ON t.local_time = h.start_local;

            UPDATE
                h
            SET
                h.end_utc = DATEADD(SECOND, h.duration_seconds, h.start_utc)
            FROM #job_history AS h;

            /* A job created in the repeated hour reads as its earlier instant: it counts as existing before @since, never after */
            UPDATE
                j
            SET
                j.created_utc = t.utc_first
            FROM #jobs AS j
            JOIN #local_times AS t
              ON t.local_time = j.created_local;

            SELECT
                @history_oldest = MIN(h.start_utc)
            FROM #job_history AS h;

            /* Job outcomes: the step_id 0 row of each run that ended at or after @since */
            INSERT
                #failed
            WITH
                (TABLOCK)
            (
                kind,
                instance_id,
                job_name,
                step_id,
                step_name,
                job_outcome,
                started_utc,
                ended_utc,
                duration_seconds,
                message,
                time_ambiguous
            )
            SELECT
                kind =
                    CASE h.run_status
                        WHEN 3
                        THEN 'job_canceled'
                        ELSE 'job_failed'
                    END,
                instance_id = h.instance_id,
                job_name = j.job_name,
                step_id = h.step_id,
                step_name = h.step_name,
                job_outcome =
                    CASE h.run_status
                        WHEN 3
                        THEN 'canceled'
                        ELSE 'failed'
                    END,
                started_utc = h.start_utc,
                ended_utc = h.end_utc,
                duration_seconds = h.duration_seconds,
                message = h.message,
                time_ambiguous = h.start_ambiguous
            FROM #job_history AS h
            JOIN #jobs AS j
              ON j.job_id = h.job_id
            WHERE h.step_id = 0
            AND   h.run_status IN (0, 3)
            AND   h.end_utc >= @since_utc;

            /*
            The next row of each history row, once, before the chain below. A CTE
            with LEAD over the whole history, read by the recursive member, was
            scanned and sorted again for each link (#597).
            */
            INSERT
                #job_next
            WITH
                (TABLOCK)
            (
                instance_id,
                job_id,
                step_id,
                run_status,
                duration_seconds,
                start_utc_first,
                start_utc,
                end_utc,
                next_instance_id
            )
            SELECT
                instance_id = h.instance_id,
                job_id = h.job_id,
                step_id = h.step_id,
                run_status = h.run_status,
                duration_seconds = h.duration_seconds,
                start_utc_first = h.start_utc_first,
                start_utc = h.start_utc,
                end_utc = h.end_utc,
                next_instance_id =
                    LEAD(h.instance_id) OVER
                    (
                        PARTITION BY
                            h.job_id
                        ORDER BY
                            h.instance_id
                    )
            FROM #job_history AS h;

            /*
            Failed steps, with the outcome of their job: the next step_id 0 row of
            the same job by instance_id, never by a comparison of local times (#529).
            Agent runs one job once at a time, so that row belongs to the same run,
            unless the step's run left no outcome row (Agent stopped during it) and
            the row is the outcome of a later run. An outcome row holds the start and
            the duration of its run, so it is a later run's when that run cannot have
            started at or before the step (a step lies inside its run), with 2 seconds
            of slack, as the order test between chain rows has (#729): Agent wrote an
            outcome row that started 1 second after the first step of its own run.
            A later run starts after the run of the step has ended, so only a step
            that lasts under 2 seconds lets the slack reach a later run, and that
            run is then still turned away by the order and end tests below unless
            it ends within 5 minutes after the step. The test is in
            UTC, and each row has two instants its local time can name in the repeated
            autumn hour: the earlier (start_utc_first) and the one it is read as
            (start_utc). The true pair of instants is always one of the four pairs of
            the two rows, so the test holds when any pair fits, and a step of the same
            run is never turned away.
            A later run that lasts long enough to cover the step passes that test too
            (#597), so the rows of the job between the step and the outcome row are
            tried as well, as a chain in the order of instance_id. If the step were in
            that run, the first row would start when the step ends, each next row
            would start when the row before it ends, and each would end by the run's
            end (with 60 seconds of slack). Each row is read as one of its two
            instants, and its end is carried to the next row from that same instant,
            so a row read as its later instant
            is followed only by rows that start at or after that instant's end:
            readings never go back from the later instant to the earlier one. The
            chain is the order test, and the instants of every row are chosen once for
            the whole chain, not row by row, because a row between that fits alone
            can sit an hour away from the row after it. A step row starts when the
            step before it ends, to within the rounding of whole seconds, so the order
            test has 2 seconds of slack, not 60: a wider one lets a later run that
            starts at the same local time, an hourly job in the repeated hour, pass for
            the step's own. Before SQL Server 2022 with no @server_time_zone
            (@time_zone is NULL), a local time names one instant and msdb times from
            before the change are an hour off, so a step that runs across the autumn
            change has a local end later than the start of the step after it. The
            chain is only its first link there, as it was before #597: the rows between
            are not tried, a step keeps the outcome of its own run, and a later run
            that covers a step is not turned away. No case reaches that path, since
            SQL Server 2022 always has a zone. A run that started in the first pass,
            with a step in the second pass, has a local start later than the step's
            local time and is the same run.
            The last row of the chain, which is the step when no row lies between, is
            the last row of its run, and a run ends when its last row ends. So the
            end of that row must also be the end of the outcome row (#618), with a
            margin on each side. msdb keeps whole seconds, and on a test instance the
            last row and the outcome row of the runs measured ended in the same
            second or one second apart, so the last row may end up to 2 seconds after
            the outcome row, which leaves room for a second boundary falling between
            the two ends.
            Agent writes the outcome row after the last step row, so a lock on
            msdb.dbo.sysjobhistory that held the write put the outcome row of a real
            run 6 seconds after its last row, and the outcome row may end up to 5
            minutes after the last row. 5 minutes is wide of a lock delay of seconds
            and short of the 9 minutes between the step and the outcome row in the
            history of #618. A later run that has only its outcome row in msdb,
            none of its own step rows, starts at or before the step and lasts long
            enough to cover it, but it does not end with it, so it is turned away
            when it ends more than 5 minutes after the step. One that ends within 5
            minutes after the step is not, and can give the step its outcome
            (constructed only). When @time_zone is NULL
            the chain is only the step, which is not the last row of its run when
            the run goes on to a later step, so there the step only has to end by
            the end of the outcome row's run plus 60 seconds, as it did before #618.
            No row, or a row of a later run, means the
            job runs, or its run left no outcome row, so the outcome is no_outcome.
            */
            WITH
                chain AS
            (
                SELECT
                    step_instance_id = h.instance_id,
                    outcome_instance_id = n.instance_id,
                    outcome_run_status = n.run_status,
                    next_instance_id =
                        CASE
                            WHEN @time_zone IS NULL
                            THEN n.instance_id
                            ELSE h.next_instance_id
                        END,
                    last_end = DATEADD(SECOND, h.duration_seconds, rs.start_utc),
                    outcome_end = DATEADD(SECOND, n.duration_seconds, ro.start_utc),
                    run_end = DATEADD(SECOND, n.duration_seconds + 60, ro.start_utc)
                FROM #job_next AS h
                CROSS APPLY
                (
                    SELECT TOP (1)
                        instance_id = o.instance_id,
                        run_status = o.run_status,
                        start_utc_first = o.start_utc_first,
                        start_utc = o.start_utc,
                        duration_seconds = o.duration_seconds
                    FROM #job_next AS o
                    WHERE o.job_id = h.job_id
                    AND   o.step_id = 0
                    AND   o.instance_id > h.instance_id
                    ORDER BY
                        o.instance_id
                ) AS n
                CROSS APPLY
                (
                    VALUES
                        (n.start_utc_first),
                        (NULLIF(n.start_utc, n.start_utc_first))
                ) AS ro (start_utc)
                CROSS APPLY
                (
                    VALUES
                        (h.start_utc_first),
                        (NULLIF(h.start_utc, h.start_utc_first))
                ) AS rs (start_utc)
                WHERE h.step_id > 0
                AND   h.run_status = 0
                AND   h.end_utc >= @since_utc
                AND   DATEADD(SECOND, 2, rs.start_utc) >= ro.start_utc

                UNION ALL

                SELECT
                    step_instance_id = c.step_instance_id,
                    outcome_instance_id = c.outcome_instance_id,
                    outcome_run_status = c.outcome_run_status,
                    next_instance_id = b.next_instance_id,
                    last_end = DATEADD(SECOND, b.duration_seconds, rb.start_utc),
                    outcome_end = c.outcome_end,
                    run_end = c.run_end
                FROM chain AS c
                JOIN #job_next AS b
                  ON  b.instance_id = c.next_instance_id
                  AND b.instance_id < c.outcome_instance_id
                CROSS APPLY
                (
                    VALUES
                        (b.start_utc_first),
                        (NULLIF(b.start_utc, b.start_utc_first))
                ) AS rb (start_utc)
                WHERE DATEADD(SECOND, 2, rb.start_utc) >= c.last_end
                AND   DATEADD(SECOND, b.duration_seconds, rb.start_utc) <= c.run_end
            )
            INSERT
                #failed
            WITH
                (TABLOCK)
            (
                kind,
                instance_id,
                job_name,
                step_id,
                step_name,
                job_outcome,
                started_utc,
                ended_utc,
                duration_seconds,
                message,
                time_ambiguous
            )
            SELECT
                kind = 'step_failed',
                instance_id = h.instance_id,
                job_name = j.job_name,
                step_id = h.step_id,
                step_name = h.step_name,
                job_outcome =
                    CASE o.run_status
                        WHEN 1
                        THEN 'succeeded'
                        WHEN 0
                        THEN 'failed'
                        WHEN 3
                        THEN 'canceled'
                        WHEN 2
                        THEN 'retry'
                        ELSE 'no_outcome'
                    END,
                started_utc = h.start_utc,
                ended_utc = h.end_utc,
                duration_seconds = h.duration_seconds,
                message = h.message,
                time_ambiguous = h.start_ambiguous
            FROM #job_history AS h
            JOIN #jobs AS j
              ON j.job_id = h.job_id
            LEFT JOIN
            (
                SELECT
                    step_instance_id = c.step_instance_id,
                    run_status = MAX(c.outcome_run_status)
                FROM chain AS c
                WHERE c.next_instance_id = c.outcome_instance_id
                AND
                (
                    (
                        @time_zone IS NULL
                        AND c.last_end <= c.run_end
                    )
                    OR
                    (
                        c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)
                        AND c.last_end <= DATEADD(SECOND, 2, c.outcome_end)
                    )
                )
                GROUP BY
                    c.step_instance_id
            ) AS o
              ON o.step_instance_id = h.instance_id
            WHERE h.step_id > 0
            AND   h.run_status = 0
            AND   h.end_utc >= @since_utc
            /* the chain is one link for each row between, and a later step can retry more than the 100 rows of the default limit */
            OPTION
            (
                MAXRECURSION 0
            );

            SELECT
                @fj_count = COUNT_BIG(*)
            FROM #failed AS f;

            /*
            Coverage. msdb trims history by a row cap for each job and in total.
            A job that existed before @since but keeps no row from before it may
            have lost rows inside the window. So may a job with no row at all,
            when all of history starts after @since.
            */
            SELECT
                @gap_jobs = COUNT_BIG(*),
                @gap_latest = MAX(g.history_from)
            FROM
            (
                SELECT
                    history_from = ISNULL(MIN(h.start_utc), @history_oldest)
                FROM #jobs AS j
                LEFT JOIN #job_history AS h
                  ON h.job_id = j.job_id
                WHERE j.created_utc < @since_utc
                GROUP BY
                    j.job_id
                HAVING
                    MIN(h.start_utc) > @since_utc
                 OR
                    (
                        MIN(h.start_utc) IS NULL
                    AND (@history_oldest IS NULL OR @history_oldest > @since_utc)
                    )
            ) AS g;

            SELECT
                @gap_names =
                    STUFF
                    (
                        (
                            SELECT
                                [text()] = N', ' + j.job_name
                            FROM #jobs AS j
                            LEFT JOIN #job_history AS h
                              ON h.job_id = j.job_id
                            WHERE j.created_utc < @since_utc
                            GROUP BY
                                j.job_id,
                                j.job_name
                            HAVING
                                MIN(h.start_utc) > @since_utc
                             OR
                                (
                                    MIN(h.start_utc) IS NULL
                                AND (@history_oldest IS NULL OR @history_oldest > @since_utc)
                                )
                            ORDER BY
                                j.job_name
                            FOR
                                XML
                                PATH(''),
                                TYPE
                        ).value('.', 'nvarchar(max)'),
                        1,
                        2,
                        N''
                    );

            IF ISNULL(@agent_status, N'') <> N'Running'
            BEGIN
                SELECT
                    @fj_status = 'not_collected',
                    @fj_reason =
                        N'SQL Server Agent is not running (' +
                        ISNULL(@agent_status, N'not found') +
                        N'), so no job runs, and no failure is not a clean night. ' +
                        CASE
                            WHEN CONVERT(integer, SERVERPROPERTY('EngineEdition')) = 4
                            THEN N'This edition, Express, has no SQL Server Agent, so this part is not_collected on every run. '
                            ELSE N''
                        END +
                        CONVERT(nvarchar(20), @fj_count) +
                        N' failure(s) found in history.';
            END;
            ELSE
            IF @gap_jobs > 0
            BEGIN
                SELECT
                    @fj_status = 'not_collected',
                    @fj_covered_from = @gap_latest,
                    @fj_reason =
                        CONVERT(nvarchar(20), @gap_jobs) +
                        N' job(s) existed before @since but msdb keeps no history for them from before it (' +
                        @gap_names +
                        N'), the latest from ' +
                        ISNULL(REPLACE(CONVERT(varchar(23), @gap_latest, 121), ' ', 'T') + N'+00:00', N'no time: msdb holds no history') +
                        N'. msdb may have trimmed rows inside the window by its row caps, or the job first ran after @since. ' +
                        CONVERT(nvarchar(20), @fj_count) +
                        N' failure(s) found.';
            END;
            ELSE
            BEGIN
                SELECT
                    @fj_status =
                        CASE
                            WHEN @fj_count > 0
                            THEN 'ok'
                            ELSE 'empty'
                        END,
                    @fj_covered_from = @since_utc,
                    @fj_reason =
                        CONVERT(nvarchar(20), @fj_count) +
                        N' failed job(s) or step(s) since @since. SQL Server Agent runs.';
            END;

            /*
            A time in the hour that repeats when daylight saving ends names two
            instants: the part says how many events it read as the later one
            */
            SELECT
                @fj_ambiguous = COUNT_BIG(*)
            FROM #failed AS f
            WHERE f.time_ambiguous = 1;

            IF @fj_ambiguous > 0
            BEGIN
                SELECT
                    @fj_reason +=
                        N' ' +
                        CONVERT(nvarchar(20), @fj_ambiguous) +
                        N' of them have a local time in the hour that repeats when daylight saving ends, which names two instants. Each is read as the later instant, once its run has ended by then, and has time_ambiguous true: it may have happened earlier, by up to an hour (the size of the daylight saving change). Tell repeats of an event apart by instance_id, not by its time.';
            END;

            /*
            Agent started inside the window, so it was down for part of it: a job
            due while it was down did not run and left no row
            */
            IF @agent_started_utc > @since_utc
            AND @agent_status = N'Running'
            BEGIN
                IF @fj_status IN ('ok', 'empty')
                BEGIN
                    SELECT
                        @fj_status = 'not_collected',
                        @fj_covered_from = @agent_started_utc;
                END;
                ELSE
                IF @agent_started_utc > @fj_covered_from
                BEGIN
                    SELECT
                        @fj_covered_from = @agent_started_utc;
                END;

                SELECT
                    @fj_reason +=
                        N' SQL Server Agent started at ' +
                        REPLACE(CONVERT(varchar(23), @agent_started_utc, 121), ' ', 'T') +
                        N'+00:00 (from ' +
                        @agent_started_from +
                        N'), after @since, so it was down for part of the window: a job due while it was down did not run and left no row.';
            END;

            /*
            Agent runs, but its start cannot be read: it may have been down for
            part of the window, so the window is never covered
            */
            IF @agent_started_utc IS NULL
            AND @agent_status = N'Running'
            BEGIN
                SELECT
                    @fj_status = 'not_collected',
                    @fj_covered_from = NULL,
                    @fj_reason +=
                        N' The start of SQL Server Agent cannot be read: sys.dm_server_services gives no last_startup_time and sys.dm_exec_sessions holds no SQLAgent session, so the reader cannot tell whether Agent was down for part of the window.';
            END;
        END TRY
        BEGIN CATCH
            SELECT
                @fj_status =
                    CASE
                        WHEN ERROR_NUMBER() IN (229, 230, 262, 297, 300, 916)
                        THEN 'unavailable'
                        ELSE 'error'
                    END,
                @fj_reason =
                    N'could not read msdb job history: error ' +
                    CONVERT(nvarchar(11), ERROR_NUMBER()) +
                    N': ' +
                    ERROR_MESSAGE();
        END CATCH;
    END;

    /*
    A part that failed with an error keeps no events, so nothing it half read
    can look like a result
    */
    IF @dl_status IN ('error', 'unavailable')
    BEGIN
        TRUNCATE TABLE #deadlocks;
    END;

    IF @bp_status IN ('error', 'unavailable')
    BEGIN
        TRUNCATE TABLE #blocked;
    END;

    IF @fj_status IN ('error', 'unavailable')
    BEGIN
        TRUNCATE TABLE #failed;
    END;

    INSERT
        #parts
    WITH
        (TABLOCK)
    (
        part_order,
        part,
        status,
        reason,
        covered_from_utc,
        source,
        events_found
    )
    SELECT
        part_order = 1,
        part = 'deadlocks',
        status = @dl_status,
        reason = @dl_reason,
        covered_from_utc = @dl_covered_from,
        source = @dl_source,
        events_found =
        (
            SELECT
                COUNT_BIG(*)
            FROM #deadlocks AS d
        )

    UNION ALL

    SELECT
        part_order = 2,
        part = 'blocked_process_reports',
        status = @bp_status,
        reason = @bp_reason,
        covered_from_utc = @bp_covered_from,
        source = @bp_source,
        events_found =
        (
            SELECT
                COUNT_BIG(*)
            FROM #blocked AS b
        )

    UNION ALL

    SELECT
        part_order = 3,
        part = 'failed_jobs',
        status = @fj_status,
        reason = @fj_reason,
        covered_from_utc = @fj_covered_from,
        source = @fj_source,
        events_found =
        (
            SELECT
                COUNT_BIG(*)
            FROM #failed AS f
        );

    /*
    The overall status is the worst part: precondition, error, unavailable,
    not_collected, ok, empty
    */
    SELECT
        @overall_status =
            CASE MIN
                 (
                     CASE p.status
                         WHEN 'precondition'
                         THEN 1
                         WHEN 'error'
                         THEN 2
                         WHEN 'unavailable'
                         THEN 3
                         WHEN 'not_collected'
                         THEN 4
                         WHEN 'ok'
                         THEN 5
                         WHEN 'empty'
                         THEN 6
                         ELSE 2
                     END
                 )
                WHEN 1
                THEN 'precondition'
                WHEN 2
                THEN 'error'
                WHEN 3
                THEN 'unavailable'
                WHEN 4
                THEN 'not_collected'
                WHEN 5
                THEN 'ok'
                ELSE 'empty'
            END
    FROM #parts AS p;

    SELECT
        @result_json =
        (
            SELECT
                status = @overall_status,
                since = REPLACE(CONVERT(varchar(23), @since_utc, 121), ' ', 'T') + '+00:00',
                as_of = REPLACE(CONVERT(varchar(23), @now_utc, 121), ' ', 'T') + '+00:00',
                version = @version,
                input_problems = JSON_QUERY(@input_problems),
                time_conversion =
                    JSON_QUERY
                    (
                        (
                            SELECT
                                server_time_zone = @time_zone,
                                zone_from = @time_zone_source,
                                method = @time_conversion
                            FOR
                                JSON
                                PATH,
                                WITHOUT_ARRAY_WRAPPER,
                                INCLUDE_NULL_VALUES
                        )
                    ),
                reasons =
                    JSON_QUERY
                    (
                        ISNULL
                        (
                            (
                                SELECT
                                    p.part,
                                    p.status,
                                    p.reason
                                FROM #parts AS p
                                WHERE p.status NOT IN ('ok', 'empty')
                                ORDER BY
                                    p.part_order
                                FOR
                                    JSON
                                    PATH
                            ),
                            N'[]'
                        )
                    ),
                parts =
                    JSON_QUERY
                    (
                        (
                            SELECT
                                deadlocks =
                                    JSON_QUERY
                                    (
                                        (
                                            SELECT
                                                p.status,
                                                p.reason,
                                                covered_from = REPLACE(CONVERT(varchar(23), p.covered_from_utc, 121), ' ', 'T') + '+00:00',
                                                p.source,
                                                p.events_found,
                                                events =
                                                    JSON_QUERY
                                                    (
                                                        ISNULL
                                                        (
                                                            (
                                                                SELECT
                                                                    event_time = REPLACE(CONVERT(varchar(23), d.event_time_utc, 121), ' ', 'T') + '+00:00',
                                                                    victim_count = d.event_xml.value('count(event/data[@name="xml_report"]/value/deadlock/victim-list/victimProcess)', 'integer'),
                                                                    process_count = d.event_xml.value('count(event/data[@name="xml_report"]/value/deadlock/process-list/process)', 'integer'),
                                                                    database_names =
                                                                        STUFF
                                                                        (
                                                                            (
                                                                                SELECT DISTINCT
                                                                                    [text()] = N', ' + n.p.value('@currentdbname', 'sysname')
                                                                                FROM d.event_xml.nodes('event/data[@name="xml_report"]/value/deadlock/process-list/process') AS n(p)
                                                                                FOR
                                                                                    XML
                                                                                    PATH(''),
                                                                                    TYPE
                                                                            ).value('.', 'nvarchar(max)'),
                                                                            1,
                                                                            2,
                                                                            N''
                                                                        ),
                                                                    deadlock_graph =
                                                                        CASE
                                                                            WHEN d.event_xml IS NULL
                                                                            THEN d.event_text
                                                                            ELSE CONVERT(nvarchar(max), d.event_xml.query('event/data[@name="xml_report"]/value/deadlock'))
                                                                        END
                                                                FROM #deadlocks AS d
                                                                ORDER BY
                                                                    d.event_time_utc
                                                                FOR
                                                                    JSON
                                                                    PATH,
                                                                    INCLUDE_NULL_VALUES
                                                            ),
                                                            N'[]'
                                                        )
                                                    )
                                            FROM #parts AS p
                                            WHERE p.part = 'deadlocks'
                                            FOR
                                                JSON
                                                PATH,
                                                WITHOUT_ARRAY_WRAPPER,
                                                INCLUDE_NULL_VALUES
                                        )
                                    ),
                                blocked_process_reports =
                                    JSON_QUERY
                                    (
                                        (
                                            SELECT
                                                p.status,
                                                p.reason,
                                                covered_from = REPLACE(CONVERT(varchar(23), p.covered_from_utc, 121), ' ', 'T') + '+00:00',
                                                p.source,
                                                threshold_seconds = @bp_threshold,
                                                p.events_found,
                                                events =
                                                    JSON_QUERY
                                                    (
                                                        ISNULL
                                                        (
                                                            (
                                                                SELECT
                                                                    event_time = REPLACE(CONVERT(varchar(23), b.event_time_utc, 121), ' ', 'T') + '+00:00',
                                                                    blocked_ms = b.event_xml.value('(event/data[@name="duration"]/value)[1]', 'bigint') / 1000,
                                                                    database_name = b.event_xml.value('(event/data[@name="database_name"]/value)[1]', 'sysname'),
                                                                    blocked_spid = b.event_xml.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocked-process/process/@spid)[1]', 'integer'),
                                                                    blocking_spid = b.event_xml.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocking-process/process/@spid)[1]', 'integer'),
                                                                    report =
                                                                        CASE
                                                                            WHEN b.event_xml IS NULL
                                                                            THEN b.event_text
                                                                            ELSE CONVERT(nvarchar(max), b.event_xml.query('event/data[@name="blocked_process"]/value/blocked-process-report'))
                                                                        END
                                                                FROM #blocked AS b
                                                                ORDER BY
                                                                    b.event_time_utc
                                                                FOR
                                                                    JSON
                                                                    PATH,
                                                                    INCLUDE_NULL_VALUES
                                                            ),
                                                            N'[]'
                                                        )
                                                    )
                                            FROM #parts AS p
                                            WHERE p.part = 'blocked_process_reports'
                                            FOR
                                                JSON
                                                PATH,
                                                WITHOUT_ARRAY_WRAPPER,
                                                INCLUDE_NULL_VALUES
                                        )
                                    ),
                                failed_jobs =
                                    JSON_QUERY
                                    (
                                        (
                                            SELECT
                                                p.status,
                                                p.reason,
                                                covered_from = REPLACE(CONVERT(varchar(23), p.covered_from_utc, 121), ' ', 'T') + '+00:00',
                                                p.source,
                                                agent_status = @agent_status,
                                                agent_started = REPLACE(CONVERT(varchar(23), @agent_started_utc, 121), ' ', 'T') + '+00:00',
                                                history_from = REPLACE(CONVERT(varchar(23), @history_oldest, 121), ' ', 'T') + '+00:00',
                                                p.events_found,
                                                events =
                                                    JSON_QUERY
                                                    (
                                                        ISNULL
                                                        (
                                                            (
                                                                SELECT
                                                                    f.kind,
                                                                    f.instance_id,
                                                                    f.job_name,
                                                                    f.step_id,
                                                                    f.step_name,
                                                                    f.job_outcome,
                                                                    started = REPLACE(CONVERT(varchar(23), f.started_utc, 121), ' ', 'T') + '+00:00',
                                                                    ended = REPLACE(CONVERT(varchar(23), f.ended_utc, 121), ' ', 'T') + '+00:00',
                                                                    f.duration_seconds,
                                                                    time_ambiguous = CONVERT(bit, f.time_ambiguous),
                                                                    f.message
                                                                FROM #failed AS f
                                                                ORDER BY
                                                                    f.started_utc,
                                                                    f.job_name,
                                                                    f.step_id
                                                                FOR
                                                                    JSON
                                                                    PATH,
                                                                    INCLUDE_NULL_VALUES
                                                            ),
                                                            N'[]'
                                                        )
                                                    )
                                            FROM #parts AS p
                                            WHERE p.part = 'failed_jobs'
                                            FOR
                                                JSON
                                                PATH,
                                                WITHOUT_ARRAY_WRAPPER,
                                                INCLUDE_NULL_VALUES
                                        )
                                    )
                            FOR
                                JSON
                                PATH,
                                WITHOUT_ARRAY_WRAPPER
                        )
                    )
            FOR
                JSON
                PATH,
                WITHOUT_ARRAY_WRAPPER,
                INCLUDE_NULL_VALUES
        );

    IF @output = 'json'
    BEGIN
        SELECT
            result = @result_json;

        RETURN;
    END;

    IF @output = 'none'
    BEGIN
        RETURN;
    END;

    /*
    Rows, also for a bad @output: the parts, with the overall status first, then
    one result set for each part's events
    */
    SELECT
        part = 'overall',
        status = @overall_status,
        reason = @input_problems,
        since_utc = TODATETIMEOFFSET(@since_utc, '+00:00'),
        as_of_utc = TODATETIMEOFFSET(@now_utc, '+00:00'),
        covered_from_utc = CONVERT(datetimeoffset(3), NULL),
        source = @time_conversion,
        events_found = CONVERT(bigint, NULL)

    UNION ALL

    SELECT
        part = p.part,
        status = p.status,
        reason = p.reason,
        since_utc = TODATETIMEOFFSET(@since_utc, '+00:00'),
        as_of_utc = TODATETIMEOFFSET(@now_utc, '+00:00'),
        covered_from_utc = TODATETIMEOFFSET(p.covered_from_utc, '+00:00'),
        source = p.source,
        events_found = p.events_found
    FROM #parts AS p;

    SELECT
        event_time_utc = TODATETIMEOFFSET(d.event_time_utc, '+00:00'),
        victim_count = d.event_xml.value('count(event/data[@name="xml_report"]/value/deadlock/victim-list/victimProcess)', 'integer'),
        process_count = d.event_xml.value('count(event/data[@name="xml_report"]/value/deadlock/process-list/process)', 'integer'),
        database_names =
            STUFF
            (
                (
                    SELECT DISTINCT
                        [text()] = N', ' + n.p.value('@currentdbname', 'sysname')
                    FROM d.event_xml.nodes('event/data[@name="xml_report"]/value/deadlock/process-list/process') AS n(p)
                    FOR
                        XML
                        PATH(''),
                        TYPE
                ).value('.', 'nvarchar(max)'),
                1,
                2,
                N''
            ),
        deadlock_graph =
            CASE
                WHEN d.event_xml IS NULL
                THEN d.event_text
                ELSE CONVERT(nvarchar(max), d.event_xml.query('event/data[@name="xml_report"]/value/deadlock'))
            END
    FROM #deadlocks AS d
    ORDER BY
        d.event_time_utc;

    SELECT
        event_time_utc = TODATETIMEOFFSET(b.event_time_utc, '+00:00'),
        blocked_ms = b.event_xml.value('(event/data[@name="duration"]/value)[1]', 'bigint') / 1000,
        database_name = b.event_xml.value('(event/data[@name="database_name"]/value)[1]', 'sysname'),
        blocked_spid = b.event_xml.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocked-process/process/@spid)[1]', 'integer'),
        blocking_spid = b.event_xml.value('(event/data[@name="blocked_process"]/value/blocked-process-report/blocking-process/process/@spid)[1]', 'integer'),
        report =
            CASE
                WHEN b.event_xml IS NULL
                THEN b.event_text
                ELSE CONVERT(nvarchar(max), b.event_xml.query('event/data[@name="blocked_process"]/value/blocked-process-report'))
            END
    FROM #blocked AS b
    ORDER BY
        b.event_time_utc;

    SELECT
        kind = f.kind,
        instance_id = f.instance_id,
        job_name = f.job_name,
        step_id = f.step_id,
        step_name = f.step_name,
        job_outcome = f.job_outcome,
        started_utc = TODATETIMEOFFSET(f.started_utc, '+00:00'),
        ended_utc = TODATETIMEOFFSET(f.ended_utc, '+00:00'),
        duration_seconds = f.duration_seconds,
        time_ambiguous = f.time_ambiguous,
        message = f.message
    FROM #failed AS f
    ORDER BY
        f.started_utc,
        f.job_name,
        f.step_id;
END;
GO
