r"""Planted defects for overnight-events-reader: proof that the tests fail on the failures in the Lesson.

Each plant is a copy of install.sql with one exact edit that brings back one failure from the
Lesson in README.md. The script installs the copy in place of the real procedure, runs the
unchanged test against it, and checks that the test fails in the case and with the error
number that belong to that defect. A plant that fails any other way, such as another case, a
crash or a lost connection, counts as not caught. The control is install.sql as it is, with
the same tests, and it must pass. Plants 9, 14 and 15 need a build that behaves a certain way
with the event files: when the NOTE lines of test_events.py, which read the files
themselves, say the build does not, such a plant that is not caught is NOT APPLICABLE ON THIS
BUILD, with the build number, and does not fail the run. At the end the script installs the
real install.sql again.

    python components/overnight-events-reader/plant_defects.py --server <server>
    python components/overnight-events-reader/plant_defects.py --server <server> --plant control --plant 7
    python components/overnight-events-reader/plant_defects.py --list
    python components/overnight-events-reader/plant_defects.py --self-test

--self-test needs no server: it feeds the code that judges each plant stub outputs of
install, test.sql and test_events.py (a plant failing in another case or with another
number, a crash, exit 0, the NOTE of another plant, a copy that does not install, a text
not in install.sql) and checks each verdict, then that every plant's text is in install.sql.

With no --plant it runs the control and then every plant, one after the other. It needs what
test.sql and test_events.py need (see README.md): sysadmin on a test instance, the database
AgentWorkflowsLab, and SQL Server Agent running. A run of everything takes about half an
hour, most of it waiting for Agent and for system_health.

It runs sqlcmd with Windows authentication (-E), or commands of your own:
    --sql-runner "sqlcmd -S <server> -d AgentWorkflowsLab -U <login> -b -i {files}"
        {files} stands for the input files, joined by commas. For SQL authentication,
        sqlcmd reads the password from the environment variable SQLCMDPASSWORD.
    --events-runner "<command with {query}>"
        passed on to test_events.py as --runner (see the top of that script).

Both runner strings are split like a POSIX shell line (shlex), so a backslash in them is
an escape: -S .\LABINST connects to .LABINST. In a Windows path or a named instance,
double each backslash, or put that part in single quotes, as in -S '.\LABINST'.

Python 3.9 or later, standard library only. The planted copies go in a temporary folder,
which the script deletes at the end.
"""

import argparse
import builtins
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.join(HERE, "install.sql")
TEST = os.path.join(HERE, "test.sql")
EVENTS = os.path.join(HERE, "test_events.py")
RESTART = os.path.join(HERE, "test-restart.sql")

# The text that follows the VALUES rows of the gain read of the deadlock part in install.sql, as far as
# the line that names @sh_cand_utc. The gain read of the blocked process part is the same text up to
# there and then names @bp_cand_utc, so this tail tells the two apart (plant 83).
GAIN_READ_TAIL = (
    "                                            ) AS o (offset_minutes)\n"
    "                                        ),\n"
    "                                        i.sqlserver_start_time\n"
    "                                    ),\n"
    "                                SYSUTCDATETIME()\n"
    "                            )\n"
    "                    FROM sys.dm_os_sys_info AS i;\n"
    "                END;\n"
    "\n"
    "                IF @time_zone IS NULL\n"
    "                OR (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)\n"
    "                BEGIN\n"
    "                    IF @tick_gain_ms > 0\n"
    "                    AND @tick_gain_ms < 2000000000\n"
    "                    BEGIN\n"
    "                        SELECT\n"
    "                            @sh_cand_utc = "
)
GAIN_READ_ROW_1 = "                                                    (DATEPART(TZOFFSET, i.sqlserver_start_time AT TIME ZONE @time_zone))"
GAIN_READ_ROW_2 = "                                                    (DATEPART(TZOFFSET, DATEADD(HOUR, 1, i.sqlserver_start_time) AT TIME ZONE @time_zone))"
# The comment keeps one mention of i.sqlserver_start_time: case 25 counts them (error 51273) to know the
# gain reads are there, and two rows fewer than the real text would stop it before it reaches its copies.
GAIN_READ_ROW_NOW = "                                                    (DATEPART(TZOFFSET, SYSDATETIMEOFFSET() AT TIME ZONE @time_zone)) /* not read at i.sqlserver_start_time */"

# number, the defect, the text in install.sql, the planted text, how often the text must
# occur, the test that must catch it, and how: (case, error number) for test.sql, or the
# start of the FAIL line for test_events.py
PLANTS = [
    (
        1,
        "the blocked process part ignores the server option, so threshold 0 with a running session reads as a quiet night",
        "    IF @bp_status IS NULL\n    AND ISNULL(@bp_threshold, 0) = 0\n",
        "    IF @bp_status IS NULL\n    AND 1 = 0\n",
        1,
        "sql",
        (2, 51020),
    ),
    (
        2,
        "the deadlock part ignores the oldest system_health event, so a window older than the files reads as covered",
        "IF @sh_oldest IS NULL OR @sh_oldest > @since_utc",
        "IF @sh_oldest IS NULL",
        1,
        "sql",
        (6, 51061),
    ),
    (
        3,
        "the jobs part reads failed steps only inside failed jobs, so a failed step in a job that succeeded is lost",
        "            WHERE h.step_id > 0\n            AND   h.run_status = 0\n",
        "            WHERE h.step_id > 0\n            AND   h.run_status = 0\n            AND   ISNULL(o.run_status, 0) <> 1\n",
        1,
        "sql",
        (7, 51072),
    ),
    (
        4,
        "the jobs part reads msdb local times as UTC",
        "                h.end_utc = DATEADD(SECOND, h.duration_seconds, h.start_utc)\n            FROM #job_history AS h;",
        "                h.start_utc = h.start_local,\n                h.end_utc = DATEADD(SECOND, h.duration_seconds, h.start_local)\n            FROM #job_history AS h;",
        1,
        "sql",
        # Which case fails first depends on the server clock. West of UTC, the local times read as UTC
        # put the runs before the window of case 7: (7, 51071). At UTC the times are right, and case 8,
        # which gives the reader another time zone, fails: (8, 51080). East of UTC, the local times read
        # as UTC put the runs after their real time, so case 7 lists runs from before its window: (7, 51077).
        ((8, 51080), (7, 51071), (7, 51077)),
    ),
    (
        5,
        "a missing permission makes the jobs part empty instead of unavailable",
        "                @fj_status = 'unavailable',\n                @fj_reason = N'this login lacks '",
        "                @fj_status = 'empty',\n                @fj_reason = N'this login lacks '",
        1,
        "sql",
        (10, 51104),
    ),
    (
        6,
        "a missing VIEW SERVER STATE makes the deadlock part empty instead of unavailable",
        "            @dl_status = 'unavailable',\n            @dl_reason = N'VIEW SERVER STATE is needed",
        "            @dl_status = 'empty',\n            @dl_reason = N'VIEW SERVER STATE is needed",
        1,
        "sql",
        (10, 51101),
    ),
    (
        7,
        "a job whose history starts after @since does not change the jobs part, so trimmed history reads as covered",
        "            IF @gap_jobs > 0\n",
        "            IF 1 = 0\n",
        1,
        "sql",
        (9, 51090),
    ),
    (
        8,
        "a blocked process session that started after @since counts as covering the whole window",
        "                IF @bp_started_utc > @since_utc\n",
        "                IF 1 = 0\n",
        1,
        "sql",
        (4, 51040),
    ),
    (
        9,
        "both event reads filter on timestamp_utc itself, so the filter is pushed into the file read",
        "AND   CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc;",
        "AND   f.timestamp_utc >= @since_utc;",
        2,
        "events",
        "the reader did not return the events",
    ),
    (
        10,
        "the message for a NULL @since gets extra text, so a caller that compares the message no longer finds it",
        "            (N'@since is required.');\n",
        "            (N'@since is required. Give a time with an offset.');\n",
        1,
        "sql",
        (1, 51010),
    ),
    (
        11,
        "the job outcomes are filtered on the start of the run, so a job that started before @since and failed after it is lost",
        "            AND   h.run_status IN (0, 3)\n            AND   h.end_utc >= @since_utc;\n",
        "            AND   h.run_status IN (0, 3)\n            AND   h.start_utc >= @since_utc;\n",
        1,
        "sql",
        (14, 51140),
    ),
    (
        12,
        "a failed step takes the next outcome row of its job also when that row is from a later run",
        "                AND   DATEADD(SECOND, 2, rs.start_utc) >= ro.start_utc\n",
        "                AND   1 = 1\n",
        1,
        "sql",
        (14, 51142),
    ),
    (
        13,
        "the roll check of the blocked process session needs more files than max_rollover_files, which counts every file kept, so rolled files read as covered",
        "                AND @bp_files >= @bp_max_files\n",
        "                AND @bp_files > @bp_max_files\n",
        1,
        "sql",
        (13, 51130),
    ),
    (
        14,
        "both event reads convert the event data with CONVERT, so one event that is not valid XML makes the part error",
        "event_xml = TRY_CONVERT(xml, f.event_data)",
        "event_xml = CONVERT(xml, f.event_data)",
        2,
        "events",
        "the deadlock part is error",
    ),
    (
        15,
        "the deadlock reason does not count the events that are not valid XML",
        "                IF @dl_unparsed > 0\n",
        "                IF 1 = 0\n",
        1,
        "events",
        "the deadlock reason does not count",
    ),
    (
        16,
        "the offset of @since is dropped, so a time written with +01:00 is read as UTC",
        "                @since_utc = CONVERT(datetime2(3), SWITCHOFFSET(@since_offset, '+00:00'));\n",
        "                @since_utc = CONVERT(datetime2(3), @since_offset);\n",
        1,
        "sql",
        (7, 51075),
    ),
    (
        17,
        "the job outcomes keep only run_status 0, so a canceled job is lost",
        "            AND   h.run_status IN (0, 3)\n            AND   h.end_utc >= @since_utc;\n",
        "            AND   h.run_status = 0\n            AND   h.end_utc >= @since_utc;\n",
        1,
        "sql",
        (14, 51143),
    ),
    (
        18,
        "the jobs part drops the @since filter, so runs from before the window are listed",
        "            AND   h.end_utc >= @since_utc",
        "",
        3,
        "sql",
        (7, 51077),
    ),
    (
        19,
        "the roll check of the blocked process session drops the file count, so one file that holds events reads as rolled",
        "                AND @bp_files >= @bp_max_files\n",
        "",
        1,
        "sql",
        (13, 51131),
    ),
    (
        20,
        "the roll check of the blocked process session drops the oldest event test, so files at their limit read as rolled in every window",
        "                AND @bp_oldest > @since_utc\n",
        "",
        1,
        "sql",
        (13, 51132),
    ),
    (
        21,
        "the blocked process part ignores the filter on the event, so a session that keeps only some reports reads as a quiet night",
        "                IF @bp_filter IS NOT NULL\n",
        "                IF 1 = 0\n",
        1,
        "sql",
        (13, 51134),
    ),
    (
        22,
        "with no session named, the reader takes the session that has run the longest even when it filters the event",
        "                CASE\n"
        "                    WHEN e.event_predicate IS NULL\n"
        "                    THEN 0\n"
        "                    ELSE 1\n"
        "                END,\n"
        "                s.create_time,\n",
        "                s.create_time,\n",
        1,
        "sql",
        (13, 51135),
    ),
    (
        23,
        "both event reads drop the @since filter, so events from before the window are listed in it",
        "AND   CONVERT(datetime2(3), f.timestamp_utc) >= @since_utc;",
        "AND   CONVERT(datetime2(3), f.timestamp_utc) >= CONVERT(datetime2(3), '19000101');",
        2,
        "events",
        "the window after the events is not empty",
    ),
    (
        24,
        "a deadlock that is not valid XML gets a victim count of 0, not NULL",
        "victim_count = d.event_xml.value('count(event/data[@name=\"xml_report\"]/value/deadlock/victim-list/victimProcess)', 'integer'),",
        "victim_count = ISNULL(d.event_xml.value('count(event/data[@name=\"xml_report\"]/value/deadlock/victim-list/victimProcess)', 'integer'), 0),",
        2,
        "events",
        "the deadlock on the & tables is not valid XML",
    ),
    (
        25,
        "a job time in the hour that repeats in autumn is read by AT TIME ZONE alone, which reads its second pass an hour early",
        "                            WHEN c.last_utc IS NOT NULL\n",
        "                            WHEN 1 = 0\n",
        1,
        "sql",
        (15, 51150),
    ),
    (
        26,
        "a repeated time whose second pass is after now is still read as its second pass, which is in the future",
        "DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc",
        "t.utc_last <= CONVERT(datetime2(3), '99990101')",
        2,
        "sql",
        (15, 51150),
    ),
    (
        27,
        "the rows output of the deadlocks part has no database_names column, so it differs from the JSON",
        "        database_names =\n"
        "            STUFF\n"
        "            (\n"
        "                (\n"
        "                    SELECT DISTINCT\n"
        "                        [text()] = N', ' + n.p.value('@currentdbname', 'sysname')\n"
        '                    FROM d.event_xml.nodes(\'event/data[@name="xml_report"]/value/deadlock/process-list/process\') AS n(p)\n'
        "                    FOR\n"
        "                        XML\n"
        "                        PATH(''),\n"
        "                        TYPE\n"
        "                ).value('.', 'nvarchar(max)'),\n"
        "                1,\n"
        "                2,\n"
        "                N''\n"
        "            ),\n",
        "",
        1,
        "sql",
        (16, 51160),
    ),
    (
        28,
        "the blocked process part never names the events and buffers its session dropped",
        "                IF @bp_dropped_events > 0\n",
        "                IF 1 = 0\n",
        1,
        "sql",
        (17, 51170),
    ),
    (
        29,
        "the blocked process part reads a fixed 0 for the events its session dropped",
        "                @bp_dropped_events = s.dropped_event_count,\n",
        "                @bp_dropped_events = 0,\n",
        1,
        "sql",
        (17, 51170),
    ),
    (
        30,
        "the blocked process part reads a fixed 0 for the buffers its session dropped",
        "                @bp_dropped_buffers = s.dropped_buffer_count,\n",
        "                @bp_dropped_buffers = 0,\n",
        1,
        "sql",
        (17, 51171),
    ),
    (
        31,
        "a session that dropped events makes the blocked process part not_collected, though the counters cannot place a drop in the window",
        "                    SELECT\n                        @bp_source +=\n",
        "                    SELECT\n                        @bp_status = 'not_collected',\n                        @bp_source +=\n",
        1,
        "sql",
        (17, 51170),
    ),
    (
        32,
        "a history row that is read as its later instant is not marked time_ambiguous",
        "                            AND  DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc\n                            THEN 1\n",
        "                            AND  DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc\n                            THEN 0\n",
        1,
        "sql",
        (18, 51180),
    ),
    (
        33,
        "the start of a history row is read from its first instant only, so a run in the repeated hour that ends inside the window is dropped (#489)",
        "                        AND  DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc\n                        THEN t.utc_last\n",
        "                        AND  1 = 0\n                        THEN t.utc_last\n",
        1,
        "sql",
        (18, 51180),
    ),
    (
        34,
        "the reason of the jobs part does not count the events with time_ambiguous true",
        "                        CONVERT(nvarchar(20), @fj_ambiguous) +\n",
        "                        N'' +\n",
        1,
        "sql",
        (18, 51181),
    ),
    (
        35,
        "the JSON of a job event says time_ambiguous false for every event",
        "time_ambiguous = CONVERT(bit, f.time_ambiguous),",
        "time_ambiguous = CONVERT(bit, 0),",
        1,
        "sql",
        (18, 51180),
    ),
    (
        36,
        "the later instant is allowed when its start is not after now, so a run can end after as_of",
        "DATEADD(SECOND, h.duration_seconds, t.utc_last) <= @now_utc",
        "t.utc_last <= @now_utc",
        2,
        "sql",
        (19, 51191),
    ),
    (
        37,
        "the job events carry no instance_id, so a caller has no key that stays the same between calls",
        "                                                                    f.instance_id,\n",
        "",
        1,
        "sql",
        (18, 51180),
    ),
    (
        38,
        "a failed step finds the outcome of its job only among the rows whose local start is at or before its own, so a step in the second pass of the repeated autumn hour, in a run that started in the first, gets no_outcome",
        "                    AND   o.instance_id > h.instance_id\n",
        "                    AND   o.instance_id > h.instance_id\n                    AND   o.start_local <= h.start_local\n",
        1,
        "sql",
        (20, 51200),
    ),
    (
        39,
        "a failed step takes the next outcome row of its job when its run could have started at or before the step, without asking that the last row of its own run ends where the outcome row's run ends, so a step whose run left no outcome row gets the outcome of a later run that ends before it, or one that lasts long enough to cover it and has only its outcome row in msdb (#618)",
        "                    OR\n                    (\n                        c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)\n                        AND c.last_end <= DATEADD(SECOND, 2, c.outcome_end)\n                    )\n",
        "                    OR\n                    1 = 1\n",
        1,
        "sql",
        (21, 51210),
    ),
    (
        40,
        "the deadlock part compares the file name before and after the reads as always equal, so a roll between its two reads is never found (#496)",
        "                OR @sh_file_before <> @sh_file_after\n",
        "                OR 1 = 0\n",
        1,
        "sql",
        (22, 51220),
    ),
    (
        41,
        "the deadlock part keeps its first oldest event time when a roll is found, instead of the later of the two reads (#496)",
        "                    IF @sh_oldest_again > @sh_oldest\n                    OR (@sh_oldest IS NULL AND @sh_oldest_again IS NOT NULL)\n",
        "                    IF 1 = 0\n",
        1,
        "sql",
        (22, 51220),
    ),
    (
        42,
        "the blocked process part compares the file name before and after the reads as always equal, so a roll between its two reads is never found (#496)",
        "                OR @bp_file_before <> @bp_file_after\n",
        "                OR 1 = 0\n",
        1,
        "sql",
        (23, 51225),
    ),
    (
        43,
        "the blocked process part keeps its first oldest event time when a roll is found, instead of the later of the two reads (#496)",
        "                    IF @bp_oldest_again > @bp_oldest\n                    OR (@bp_oldest IS NULL AND @bp_oldest_again IS NOT NULL)\n",
        "                    IF 1 = 0\n",
        1,
        "sql",
        (23, 51225),
    ),
    (
        44,
        "the blocked process part keeps its first file count when a roll is found, so the reason names the count of the files before the roll (#496)",
        "                            @bp_oldest = @bp_oldest_again,\n                            @bp_files = @bp_files_again;\n",
        "                            @bp_oldest = @bp_oldest_again;\n",
        1,
        "sql",
        (23, 51225),
    ),
    (
        45,
        "the rows between a failed step and its outcome row are never tried, as on the fixed offset path, so a step whose run left no outcome row gets the outcome of a later run that lasts long enough to cover it (#597)",
        "                            WHEN @time_zone IS NULL\n",
        "                            WHEN 1 = 1\n",
        1,
        "sql",
        (24, 51240),
    ),
    (
        46,
        "the rows between a failed step and its outcome row are tried only as their earlier instant, so a step in the second pass of a run that started in the first has no_outcome (#597)",
        "                        (b.start_utc_first),\n                        (NULLIF(b.start_utc, b.start_utc_first))\n",
        "                        (b.start_utc_first)\n",
        1,
        "sql",
        (24, 51240),
    ),
    (
        47,
        "the rows between a failed step and its outcome row may start up to a minute before the step ends, so a later run of an hourly job in the repeated hour, at the same local time, gives the step its outcome (#597)",
        "WHERE DATEADD(SECOND, 2, rb.start_utc)",
        "WHERE DATEADD(SECOND, 60, rb.start_utc)",
        1,
        "sql",
        (24, 51240),
    ),
    (
        48,
        "the rows between a failed step and its outcome row need not follow one another, each only ends by the end of the run, so a later run whose rows are an hour apart gives the step its outcome (#597)",
        "WHERE DATEADD(SECOND, 2, rb.start_utc) >= c.last_end\n                AND   DATEADD(SECOND, b.duration_seconds, rb.start_utc) <= c.run_end\n",
        "WHERE DATEADD(SECOND, b.duration_seconds, rb.start_utc) <= c.run_end\n",
        1,
        "sql",
        (24, 51240),
    ),
    (
        49,
        "the end of a row between is carried to the next row from the instant the row is read as, not from the instant it was tried at, so the readings of two rows no longer follow one another and a run in the first pass whose rows read as their later instant has no_outcome (#597)",
        "last_end = DATEADD(SECOND, b.duration_seconds, rb.start_utc),",
        "last_end = DATEADD(SECOND, b.duration_seconds, b.start_utc),",
        1,
        "sql",
        (24, 51240),
    ),
    (
        50,
        "the rows between a failed step and its outcome row may start up to 9 seconds before the step ends, so a failed step of 3 seconds in an hourly job in the repeated hour gets the outcome of the later run (#597)",
        "WHERE DATEADD(SECOND, 2, rb.start_utc)",
        "WHERE DATEADD(SECOND, 9, rb.start_utc)",
        1,
        "sql",
        (24, 51240),
    ),
    (
        51,
        "the rows between a failed step and its outcome row may not start before the step ends, so a row that starts 2 seconds early, which whole seconds allow, gives the step of its own run no_outcome (#597)",
        "WHERE DATEADD(SECOND, 2, rb.start_utc)",
        "WHERE DATEADD(SECOND, 0, rb.start_utc)",
        1,
        "sql",
        (24, 51240),
    ),
    (
        52,
        "the rows between a failed step and its outcome row may start 1 second before the step ends at most, so a row that starts 2 seconds early gives the step of its own run no_outcome (#597)",
        "WHERE DATEADD(SECOND, 2, rb.start_utc)",
        "WHERE DATEADD(SECOND, 1, rb.start_utc)",
        1,
        "sql",
        (24, 51240),
    ),
    (
        53,
        "the rows between a failed step and its outcome row are tried only as the instant they are read as at the time of the call, so a run in the first pass whose later rows read as the later instant has no_outcome (#597)",
        "                        (b.start_utc_first),\n                        (NULLIF(b.start_utc, b.start_utc_first))\n",
        "                        (b.start_utc)\n",
        1,
        "sql",
        (24, 51240),
    ),
    (
        54,
        "the deadlock part keeps no oldest time when the read of the first file by its name gives no row, so a first file that went away makes the files read as holding no event (#629)",
        "                    IF @sh_oldest IS NULL\n",
        "                    IF 1 = 0\n",
        1,
        "sql",
        (26, 51255),
    ),
    (
        55,
        "the deadlock part keeps its first oldest time after a roll when the read of the first file by its name gives no row, instead of reading over every file (#629)",
        "                        IF @sh_oldest_again IS NULL\n",
        "                        IF 1 = 0\n",
        1,
        "sql",
        (26, 51256),
    ),
    (
        56,
        "the deadlock part reads its oldest time from the last file the function returns, not the first (#629)",
        "                SELECT TOP (1)\n                    @sh_first_file = f.file_name\n",
        "                SELECT\n                    @sh_first_file = f.file_name\n",
        1,
        "sql",
        ((6, 51061), (22, 51220), (25, 51252)),
    ),
    (
        57,
        "the deadlock part reads its second oldest time, after a roll, from the last file the function returns, not the first (#629)",
        "                    SELECT TOP (1)\n                        @sh_first_file = f.file_name\n",
        "                    SELECT\n                        @sh_first_file = f.file_name\n",
        1,
        "sql",
        ((22, 51220), (25, 51253)),
    ),
    (
        58,
        "the deadlock part drops the file filter and reads the files of another session whose file name starts with its prefix (#644)",
        "                    @sh_own_like = @sh_prefix_like + N'[0-9]%.' + @sh_extension_like,\n                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.' + @sh_extension_like;\n",
        "                    @sh_own_like = N'%',\n                    @sh_foreign_like = N'';\n",
        1,
        "sql",
        (27, 51262),
    ),
    (
        59,
        "the deadlock part loosens the file filter to the prefix and any name, as <prefix>_*.xel matches and reads the files of another session whose file name starts with its prefix (#644)",
        "                    @sh_own_like = @sh_prefix_like + N'[0-9]%.' + @sh_extension_like,\n                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.' + @sh_extension_like;\n",
        "                    @sh_own_like = @sh_prefix_like + N'%.' + @sh_extension_like,\n                    @sh_foreign_like = N'';\n",
        1,
        "sql",
        (27, 51262),
    ),
    (
        60,
        "the blocked process part drops the file filter and reads the files of another session whose file name starts with its prefix (#644)",
        "                    @bp_own_like = @bp_prefix_like + N'[0-9]%.' + @bp_extension_like,\n                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.' + @bp_extension_like;\n",
        "                    @bp_own_like = N'%',\n                    @bp_foreign_like = N'';\n",
        1,
        "sql",
        (28, 51264),
    ),
    (
        61,
        "the blocked process part loosens the file filter to the prefix and any name, as <prefix>_*.xel matches and reads the files of another session whose file name starts with its prefix (#644)",
        "                    @bp_own_like = @bp_prefix_like + N'[0-9]%.' + @bp_extension_like,\n                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.' + @bp_extension_like;\n",
        "                    @bp_own_like = @bp_prefix_like + N'%.' + @bp_extension_like,\n                    @bp_foreign_like = N'';\n",
        1,
        "sql",
        (28, 51264),
    ),
    (
        62,
        "the deadlock part drops only the NOT LIKE half of the file filter, so the files of another session whose file name puts a digit after its prefix are read (#644)",
        "                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.' + @sh_extension_like;\n",
        "                    @sh_foreign_like = N'';\n",
        1,
        "sql",
        (27, 51262),
    ),
    (
        63,
        "the blocked process part drops only the NOT LIKE half of the file filter, so the files of another session whose file name puts a digit after its prefix are read (#644)",
        "                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.' + @bp_extension_like;\n",
        "                    @bp_foreign_like = N'';\n",
        1,
        "sql",
        (28, 51264),
    ),
    (
        64,
        "the deadlock part ends its file filter in a literal .xel, so under a case-sensitive server collation it drops every file of a session that writes .XEL (#644)",
        "                    @sh_own_like = @sh_prefix_like + N'[0-9]%.' + @sh_extension_like,\n                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.' + @sh_extension_like;\n",
        "                    @sh_own_like = @sh_prefix_like + N'[0-9]%.xel',\n                    @sh_foreign_like = @sh_prefix_like + N'%[^0-9]%.xel';\n",
        1,
        "sql",
        (29, 51267),
    ),
    (
        65,
        "the blocked process part ends its file filter in a literal .xel, so under a case-sensitive server collation it drops every file of a session that writes .XEL (#644)",
        "                    @bp_own_like = @bp_prefix_like + N'[0-9]%.' + @bp_extension_like,\n                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.' + @bp_extension_like;\n",
        "                    @bp_own_like = @bp_prefix_like + N'[0-9]%.xel',\n                    @bp_foreign_like = @bp_prefix_like + N'%[^0-9]%.xel';\n",
        1,
        "sql",
        (29, 51268),
    ),
    (
        66,
        "the end test of a failed step has no lower bound, so a later run that has only its outcome row in msdb and ends after the step gives the step its outcome (#618)",
        "                        c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)\n                        AND c.last_end <= DATEADD(SECOND, 2, c.outcome_end)\n",
        "                        c.last_end <= DATEADD(SECOND, 2, c.outcome_end)\n",
        1,
        "sql",
        (21, 51210),
    ),
    (
        67,
        "the end test of a failed step has no upper bound, so a later run that ends before the step ends gives the step its outcome (#618)",
        "                        c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)\n                        AND c.last_end <= DATEADD(SECOND, 2, c.outcome_end)\n",
        "                        c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)\n",
        1,
        "sql",
        (21, 51210),
    ),
    (
        68,
        "the end test of a failed step allows the end of the outcome row's run to be 2 seconds after the last row at most, so an outcome row that Agent wrote 6 seconds or 4 minutes after the last step row gives the step no_outcome (#618)",
        "c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)",
        "c.last_end >= DATEADD(SECOND, -2, c.outcome_end)",
        1,
        "sql",
        (21, 51210),
    ),
    (
        69,
        "the end test of a failed step allows the end of the outcome row's run to be 10 minutes after the last row, so a later run that has only its outcome row and ends 9 minutes after the step gives the step its outcome (#618)",
        "c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)",
        "c.last_end >= DATEADD(MINUTE, -10, c.outcome_end)",
        1,
        "sql",
        (21, 51210),
    ),
    (
        70,
        "the end test of a failed step allows the end of the outcome row's run to be 3 minutes after the last row at most, so an outcome row that Agent wrote 4 minutes after the last step row gives the step no_outcome (#618)",
        "c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)",
        "c.last_end >= DATEADD(MINUTE, -3, c.outcome_end)",
        1,
        "sql",
        (21, 51210),
    ),
    (
        71,
        "the end test of a failed step allows the last row to end 3 seconds after the end of the outcome row's run, so a step that ends 3 seconds after the outcome row's run is given that row's outcome (#618)",
        "c.last_end <= DATEADD(SECOND, 2, c.outcome_end)",
        "c.last_end <= DATEADD(SECOND, 3, c.outcome_end)",
        1,
        "sql",
        (21, 51210),
    ),
    (
        72,
        "the end test of a failed step turns away an outcome row whose run ends exactly 5 minutes after the last row, because the 5 minute bound is exclusive, so a step whose outcome row ends 300 seconds after it gives no_outcome (#618)",
        "c.last_end >= DATEADD(MINUTE, -5, c.outcome_end)",
        "c.last_end > DATEADD(MINUTE, -5, c.outcome_end)",
        1,
        "sql",
        (21, 51210),
    ),
    (
        73,
        "the start test of a failed step has no slack, so an outcome row that Agent wrote 1 second after the first step of its own run gives that step no_outcome (#729)",
        "                AND   DATEADD(SECOND, 2, rs.start_utc) >= ro.start_utc\n",
        "                AND   rs.start_utc >= ro.start_utc\n",
        1,
        "sql",
        (30, 51270),
    ),
    (
        74,
        "the start test of a failed step has 5 minutes of slack, so a later run that started 4 minutes after the step and has only its outcome row gives the step its outcome (#729)",
        "                AND   DATEADD(SECOND, 2, rs.start_utc) >= ro.start_utc\n",
        "                AND   DATEADD(SECOND, 300, rs.start_utc) >= ro.start_utc\n",
        1,
        "sql",
        (14, 51142),
    ),
    (
        75,
        "the deadlock part floors its start at the time in the name of the file the session writes to now, whatever c is, as the first rule of #735 did: after a roll the current file is seconds newer than the start, so a window inside an older file of the run reads not_collected (#730)",
        "                IF @time_zone IS NULL\n                OR (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)\n                BEGIN\n                    IF @tick_gain_ms > 0\n                    AND @tick_gain_ms < 2000000000\n                    BEGIN\n                        SELECT\n                            @sh_cand_utc = DATEADD(MILLISECOND, CONVERT(integer, @tick_gain_ms), @sh_started_utc);\n                    END;\n\n                    SELECT\n                        @sh_name_text =\n                            CASE\n                                WHEN CHARINDEX(N'_', REVERSE(@sh_file)) > 1\n                                THEN RIGHT(@sh_file, CHARINDEX(N'_', REVERSE(@sh_file)) - 1)\n                            END;\n\n                    SELECT\n                        @sh_name_text =\n                            CASE\n                                WHEN CHARINDEX(N'.', REVERSE(@sh_name_text)) > 0\n                                THEN LEFT(@sh_name_text, LEN(@sh_name_text) - CHARINDEX(N'.', REVERSE(@sh_name_text)))\n                                ELSE @sh_name_text\n                            END;\n\n                    IF LEN(@sh_name_text) BETWEEN 1 AND 18\n                    AND @sh_name_text NOT LIKE N'%[^0-9]%'\n                    AND TRY_CONVERT(bigint, @sh_name_text) >= @min_name_ticks\n                    BEGIN\n                        SELECT\n                            @sh_name_ticks = CONVERT(bigint, @sh_name_text);\n\n                        SELECT\n                            @sh_name_utc =\n                                DATEADD\n                                (\n                                    MILLISECOND,\n                                    CONVERT(integer, (@sh_name_ticks % 864000000000) / 10000),\n                                    DATEADD\n                                    (\n                                        DAY,\n                                        CONVERT(integer, @sh_name_ticks / 864000000000),\n                                        CONVERT(datetime2(3), N'16010101', 112)\n                                    )\n                                );\n\n                        IF @sh_name_utc <= @now_utc\n                        AND (@sh_cand_utc IS NULL OR @sh_name_utc < @sh_cand_utc)\n",
        "                IF 1 = 1\n                BEGIN\n                    IF @tick_gain_ms > 0\n                    AND @tick_gain_ms < 2000000000\n                    BEGIN\n                        SELECT\n                            @sh_cand_utc = DATEADD(MILLISECOND, CONVERT(integer, @tick_gain_ms), @sh_started_utc);\n                    END;\n\n                    SELECT\n                        @sh_name_text =\n                            CASE\n                                WHEN CHARINDEX(N'_', REVERSE(@sh_file)) > 1\n                                THEN RIGHT(@sh_file, CHARINDEX(N'_', REVERSE(@sh_file)) - 1)\n                            END;\n\n                    SELECT\n                        @sh_name_text =\n                            CASE\n                                WHEN CHARINDEX(N'.', REVERSE(@sh_name_text)) > 0\n                                THEN LEFT(@sh_name_text, LEN(@sh_name_text) - CHARINDEX(N'.', REVERSE(@sh_name_text)))\n                                ELSE @sh_name_text\n                            END;\n\n                    IF LEN(@sh_name_text) BETWEEN 1 AND 18\n                    AND @sh_name_text NOT LIKE N'%[^0-9]%'\n                    AND TRY_CONVERT(bigint, @sh_name_text) >= @min_name_ticks\n                    BEGIN\n                        SELECT\n                            @sh_name_ticks = CONVERT(bigint, @sh_name_text);\n\n                        SELECT\n                            @sh_name_utc =\n                                DATEADD\n                                (\n                                    MILLISECOND,\n                                    CONVERT(integer, (@sh_name_ticks % 864000000000) / 10000),\n                                    DATEADD\n                                    (\n                                        DAY,\n                                        CONVERT(integer, @sh_name_ticks / 864000000000),\n                                        CONVERT(datetime2(3), N'16010101', 112)\n                                    )\n                                );\n\n                        IF @sh_name_utc <= @now_utc\n",
        1,
        "sql",
        ((25, 51257), (25, 51259), (25, 51269)),
    ),
    (
        76,
        "the deadlock part reads no start without a time zone name: with no zone name it takes create_time alone, so a window at the oldest event of the first file reads covered on an instance that has rolled its files, as it did before the file time floor of #735 (#17)",
        "                IF @time_zone IS NULL\n                OR (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)\n                BEGIN\n                    IF @tick_gain_ms > 0\n                    AND @tick_gain_ms < 2000000000\n                    BEGIN\n                        SELECT\n                            @sh_cand_utc = DATEADD(",
        "                IF (@tick_gain_ms > 0 AND @tick_gain_ms < 2000000000)\n                BEGIN\n                    IF @tick_gain_ms > 0\n                    AND @tick_gain_ms < 2000000000\n                    BEGIN\n                        SELECT\n                            @sh_cand_utc = DATEADD(",
        1,
        "sql",
        (25, 51271),
    ),
    (
        77,
        "the gain of the tick count over the clock takes the start of the instance as UTC, though it is local time, so a server whose clock is not UTC reads a gain that is the offset too large and the start is the current file (#17)",
        "                                        MINUTE,\n                                        0 -\n",
        "                                        MINUTE,\n                                        0 *\n",
        2,
        "sql",
        (25, 51272),
    ),
    (
        78,
        "the job history read keeps the rows that end no earlier than 11 hours before @since, not 26, so a run whose raw local time is 12 hours before @since (a zone 12 hours behind UTC) is lost (#4)",
        "DATEADD(SECOND, x.duration_seconds, x.start_local) >= DATEADD(HOUR, -26, @since_utc)",
        "DATEADD(SECOND, x.duration_seconds, x.start_local) >= DATEADD(HOUR, -11, @since_utc)",
        1,
        "sql",
        # The run of job n is 12 hours before @since by the raw local time, so case 32 reports it lost
        # in its second check. A margin of 1 hour is caught earlier, by case 15, whose Eastern runs end
        # 4 hours before @since by the raw local time.
        (32, 51291),
    ),
    (
        79,
        "the job history read drops the oldest row of each job, so a job that was made before @since and keeps rows only inside the window reads as one whose history was trimmed (#4)",
        "OR CONVERT(bigint, h.run_date) * 1000000 + h.run_time = o.oldest_key",
        "OR 1 = 0",
        1,
        "sql",
        (32, 51290),
    ),
    (
        80,
        "the job history read keeps the oldest row of each job only when it is a step_id 0 row, so an oldest row of a step that ties with another oldest row is dropped (#4)",
        "OR CONVERT(bigint, h.run_date) * 1000000 + h.run_time = o.oldest_key",
        "OR (CONVERT(bigint, h.run_date) * 1000000 + h.run_time = o.oldest_key AND h.step_id = 0)",
        1,
        "sql",
        (32, 51293),
    ),
    (
        81,
        "the pushed bound of the oldest-time read of a session of more than one partition is turned to >= (plant P3 of the review of PR 111): the read keeps the rows at or after the first row, not at or before it, so it keeps another count or none and the whole-file fallback runs (#11)",
        "WHERE f.timestamp_utc <= @sh_first_time;",
        "WHERE f.timestamp_utc >= @sh_first_time;",
        2,
        "sql",
        # Case 31 reads the filtered read through a copy that counts its rows, and expects the count of the rows
        # at or before the first row. On a build that ignores both <= and >= the count is the same, so the plant
        # would pass there and be reported NOT CAUGHT: none of the builds measured does (the 2022 build keeps
        # no row for >=).
        (31, 51287),
    ),
    (
        82,
        "the pushed bound of the oldest-time read of a session of more than one partition is taken out (plant P11out): the read keeps every row, which is what a build that ignores the bound keeps with it, so only a build where the bound filters can tell the two apart (#11)",
        "WHERE f.timestamp_utc <= @sh_first_time;",
        "WHERE 1 = 1;",
        2,
        "sql",
        # Where the build filters the bound, the copy of case 31 counts all rows, not the rows at or before
        # the first row, and fails with error 51287. Where the build ignores the bound, both reads keep every
        # row and the plant passes: NOT APPLICABLE ON THIS BUILD, by the NOTE that case 31 prints.
        (31, 51287),
    ),
    (
        83,
        "the gain read of the deadlock part takes the offset at the instance start alone, not the smaller of the offsets at the start and an hour after it: the second row of the first gain read is taken out (#157)",
        GAIN_READ_ROW_1 + ",\n" + GAIN_READ_ROW_2 + "\n" + GAIN_READ_TAIL,
        GAIN_READ_ROW_1 + "\n" + GAIN_READ_TAIL,
        1,
        "sql",
        # Case 25 runs a copy at a fixed instance start in the first pass of the hour that daylight saving
        # repeats, where the offset an hour later is smaller. The zone of the other copy has no daylight
        # saving, so it gives both readers the same gain and cannot catch this plant.
        (25, 51275),
    ),
    (
        84,
        "the gain read of the deadlock part takes the offset an hour after the instance start alone, not the smaller of the offsets at the start and an hour after it: the first row of the first gain read is taken out (#176)",
        GAIN_READ_ROW_1 + ",\n" + GAIN_READ_ROW_2 + "\n" + GAIN_READ_TAIL,
        GAIN_READ_ROW_2 + "\n" + GAIN_READ_TAIL,
        1,
        "sql",
        # Case 25 runs a copy at a fixed instance start half an hour before daylight saving starts, where the offset
        # at the start is the smaller one. The other two copies start where the offset an hour later is the
        # smaller one, so this reader reads the right gain there and cannot be caught by them.
        (25, 51277),
    ),
    (
        85,
        "the gain read of the deadlock part takes the offset of now in the zone, not the smaller of the offsets at the instance start and an hour after it: the two rows of the first gain read are replaced by one row that reads the offset of the clock now (#176)",
        GAIN_READ_ROW_1 + ",\n" + GAIN_READ_ROW_2 + "\n" + GAIN_READ_TAIL,
        GAIN_READ_ROW_NOW + "\n" + GAIN_READ_TAIL,
        1,
        "sql",
        # Case 25 runs three copies, and which one catches this reader depends on the season of the server's
        # clock: in northern winter the W. Europe copies read the right offset (60), so the AUS Eastern copy
        # (offset of now 660, right offset 600) catches it, error 51278. In northern summer the offset of now
        # in W. Europe is 120 and the first copy catches it, error 51275 (the AUS Eastern copy would read
        # 600, the right offset, and pass). A change of offset in either zone would move these dates, and
        # case 25 reads the zones for a fixed January and July date and stops with error 51279 if a season
        # has no copy that catches this reader.
        ((25, 51275), (25, 51278)),
    ),
    (
        86,
        "the deadlock part reads a window that starts less than 1 second after the start of the session as before the start: it compares @since with the start plus 1 second, so a window 400 ms after a restart reads not_collected instead of covered from @since (#17)",
        "IF @sh_started_utc > @since_utc\n",
        "IF DATEADD(SECOND, 1, @sh_started_utc) > @since_utc\n",
        1,
        "restart",
        # test-restart.sql, restart 1b where the first pass has the bound of 250 ms (error 51209): that pass
        # puts the window of 1b 400 ms after the start, so it fails there, before 1c. Where the first pass has
        # the bound of 1500 ms there is one pass and 1b puts the window 1650 ms after the first file, which this
        # reader reads covered (the forced pass is not run there, and would read covered too), so restart 1c
        # catches it (error 51213): its window is 100 ms after the start the reader states, which is
        # before the start plus 1 second whatever the branch. Restart 1 comes before both and reads
        # not_collected from this reader as it should.
        (51209, 51213),
    ),
    (
        87,
        "the deadlock part reads a window that starts less than 250 ms after the start of the session as before the start: it compares @since with the start plus 250 ms, so a window 100 ms after the start of a restarted session reads not_collected instead of covered from @since (#196). The same reader with 350 ms is caught the same way, since 400 ms of restart 1b is after both",
        "IF @sh_started_utc > @since_utc\n",
        "IF DATEADD(MILLISECOND, 250, @sh_started_utc) > @since_utc\n",
        1,
        "restart",
        # Restart 1b puts its window 400 ms after the start (1650 ms on the branch of 1500 ms), which is after the
        # start plus 250 ms and plus 350 ms, so it passes this reader on both branches. Restart 1c puts the window
        # 100 ms after the start the reader states, on every build and branch, so it is the case that catches it.
        51213,
    ),
    (
        88,
        "the deadlock part reads its start without the gain of the tick count over the clock: the candidate start c is not create_time plus the gain, so the start is the later of create_time and the time of the file the session writes to now (#196)",
        "                            @sh_cand_utc = DATEADD(MILLISECOND, CONVERT(integer, @tick_gain_ms), @sh_started_utc);\n",
        "                            @sh_cand_utc = NULL;\n",
        1,
        "restart",
        # On a build whose tick count lags the clock (a gain of 0 or less, as on Windows) the reader has no gain and
        # reads create_time, so this reader is the real one and no window of restart 1 to 2 can tell them apart, on
        # either bound branch. Restart 1d runs a copy of the reader with a gain of its own on every build, so it is
        # the case that catches it (error 51214). test.sql case 25 (error 51272) catches it too.
        51214,
    ),
    (
        89,
        "the deadlock part reads create_time as the start of system_health: the candidate start from the gain and from the time of the file is never taken (#196)",
        "                    IF @sh_cand_utc > @sh_started_utc\n",
        "                    IF 1 = 0\n",
        1,
        "restart",
        # As plant 88, the real reader reads create_time on a build with no gain, so only the copy of restart 1d
        # shows this reader, on every build (error 51214). test.sql case 25 catches it too (error 51271).
        51214,
    ),
    (
        90,
        "the deadlock part compares @since with the start of the session plus 100 ms, so a window 50 ms after the start of a restarted session reads not_collected instead of covered from @since (#123)",
        "IF @sh_started_utc > @since_utc\n",
        "IF DATEADD(MILLISECOND, 100, @sh_started_utc) > @since_utc\n",
        1,
        "restart",
        # Restart 1b puts its window 400 ms after the start (1650 ms on the branch of 1500 ms) and restart 1c puts
        # its window exactly 100 ms after the start the reader states, which is not before the start plus 100 ms,
        # so this reader passes both. Restart 1c2 puts a window 50 ms after the start, which is the case that
        # catches it (error 51216).
        51216,
    ),
    (
        91,
        "the deadlock part states the oldest event of the files as the start of its coverage when a window starts before that event, though the session restarted after it: covered_from is the oldest event, from before the restart (#123)",
        "                                WHEN @sh_started_utc > @sh_oldest\n                                THEN @sh_started_utc\n",
        "                                WHEN 1 = 0\n                                THEN @sh_started_utc\n",
        1,
        "restart",
        # The windows of restart 1 start after the oldest event of the files, so they take the other branch and
        # this reader answers them as it should. Restart 1e puts a window before the oldest event, which is the
        # case that catches it (error 51217).
        51217,
    ),
]


# Plants whose defect cannot show on some builds, and the NOTE text that test_events.py prints
# on such a build. test_events.py decides the build from the system_health files themselves,
# not from what the reader returns, so a planted reader cannot change it. A plant that is not
# caught on a build that the control or its own run marks this way, and whose own run passes
# as the control does, is not applicable there, and does not fail the run.
# Plants 64 and 65 take their NOTE from test.sql case 29, which decides from the files of its own
# session whether this server compares f.file_name without case.
NOT_APPLICABLE = {
    9: "returns every deadlock of the test also through a timestamp_utc filter pushed into the file read",
    14: "writes the deadlock on the & tables as valid XML",
    15: "writes the deadlock on the & tables as valid XML",
    24: "writes the deadlock on the & tables as valid XML",
    82: "ignores or misreads a pushed timestamp_utc bound",
    64: "compares f.file_name without case",
    65: "compares f.file_name without case",
}


def build_notes(out):
    """The NOTE lines of a test_events.py run."""
    return [line for line in out.splitlines() if line.startswith("NOTE ")]


def python_argv(script):
    argv = [sys.executable]
    if sys.flags.isolated:
        argv.append("-I")
    if sys.flags.dont_write_bytecode:
        argv.append("-B")
    return argv + [script]


# A call that never returns would hold the run, and the planted reader installed, for good (#496).
# test.sql takes a few minutes, so the limit is far above that.
SQL_TIMEOUT_SECONDS = 1800


def run_limited(argv, seconds):
    """(exit code, output). A call over `seconds` is killed and gives exit 124 and a line that says so."""
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        return 124, "timed out after %d seconds: %s" % (seconds, " ".join(argv)[:200])
    return proc.returncode, proc.stdout


def run_sql(runner, files, seconds=None):
    argv = [part.replace("{files}", ",".join(files)) for part in runner]
    return run_limited(argv, seconds or SQL_TIMEOUT_SECONDS)


def run_events(args):
    argv = python_argv(EVENTS)
    if args.events_runner:
        argv += ["--runner", args.events_runner]
    else:
        argv += ["--server", args.server]
    argv += ["--wait-seconds", str(args.wait_seconds)]
    return run_limited(argv, args.wait_seconds + SQL_TIMEOUT_SECONDS)


def install(runner, path):
    code, out = run_sql(runner, [path])
    if code != 0 or re.search(r"^Msg \d+", out, re.M):
        return "install failed (exit %d): %s" % (code, out.strip()[-600:])
    return None


def sql_failure(out):
    match = re.search(r"FAILED in case (\d+): error (\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else None


def run_control(args, runner, notes):
    lines = []
    ok = True
    problem = install(runner, INSTALL)
    if problem:
        return False, ["FAIL control: " + problem]
    code, out = run_sql(runner, [TEST])
    if code == 0 and "ALL CASES PASSED" in out:
        lines.append("PASS control test.sql: " + next((line.strip() for line in out.splitlines() if "ALL CASES PASSED" in line), "ALL CASES PASSED"))
        lines += [line for line in out.splitlines() if line.startswith("SKIP ")]
    else:
        ok = False
        lines.append("FAIL control test.sql (exit %d): %s" % (code, out.strip()[-600:]))
    code, out = run_events(args)
    notes += build_notes(out)
    if code == 0 and "EVENT TEST PASSED" in out:
        lines.append("PASS control test_events.py: EVENT TEST PASSED")
        lines += build_notes(out)
    else:
        ok = False
        lines.append("FAIL control test_events.py (exit %d): %s" % (code, out.strip()[-600:]))
    return ok, lines


def not_applicable(number, notes):
    """The NOTE line that makes a plant not applicable on this build, or None."""
    marker = NOT_APPLICABLE.get(number)
    return next((line for line in notes if marker and marker in line), None)


def sql_expected(expected):
    """The (case, error) pairs that count as caught: one pair, or a tuple of pairs."""
    return expected if isinstance(expected[0], tuple) else (expected,)


def sql_expected_text(expected):
    return " or ".join("case %d, error %d" % pair for pair in sql_expected(expected))


def restart_expected_text(expected):
    return " or ".join(str(number) for number in (expected if isinstance(expected, tuple) else (expected,)))


def run_plant(args, runner, folder, source, plant, notes):
    """(ok, line). A plant that is not applicable on this build counts as ok, with a NOT APPLICABLE line."""
    number, defect, old, new, times, kind, expected = plant
    label = "plant %d (%s)" % (number, defect)
    if source.count(old) != times:
        return False, "NOT PLANTED %s: the text occurs %d times in install.sql, expected %d" % (label, source.count(old), times)
    path = os.path.join(folder, "install_plant_%d.sql" % number)
    try:
        with open(path, "w") as handle:
            handle.write(source.replace(old, new))
        problem = install(runner, path)
        if problem:
            return False, "NOT CAUGHT %s: %s" % (label, problem)
        if kind == "sql":
            code, out = run_sql(runner, [TEST])
            got = sql_failure(out)
            allowed = sql_expected(expected)
            if code != 0 and "ALL CASES PASSED" not in out and got in allowed:
                return True, "CAUGHT %s: test.sql case %d, error %d" % ((label,) + got)
            # test.sql prints the NOTE for a sql plant from the server alone, so a planted reader cannot change it.
            note = not_applicable(number, build_notes(out))
            if note and code == 0 and "ALL CASES PASSED" in out:
                return True, "NOT APPLICABLE ON THIS BUILD %s: test.sql passed, and %s" % (label, note)
            if got is None:
                detail = "the test passed" if "ALL CASES PASSED" in out else "exit %d, no failed case: %s" % (code, out.strip()[-300:])
            else:
                detail = "case %d, error %d, expected %s" % (got + (sql_expected_text(expected),))
            return False, "NOT CAUGHT %s: %s" % (label, detail)
        if kind == "restart":
            # test-restart.sql stops and starts system_health, so a plant of this kind runs last in a full run, and
            # it is caught by the error number of its check: sqlcmd -b prints "Msg <number>, Level 16" for a THROW.
            code, out = run_sql(runner, [RESTART])
            match = re.search(r"^Msg (\d+), Level \d+", out, re.M)
            got = int(match.group(1)) if match else None
            allowed = expected if isinstance(expected, tuple) else (expected,)
            if code != 0 and "RESTART TEST PASSED" not in out and got in allowed:
                return True, "CAUGHT %s: test-restart.sql error %d" % (label, got)
            if got is None:
                detail = "the test passed" if "RESTART TEST PASSED" in out else "exit %d, no error number: %s" % (code, out.strip()[-300:])
            else:
                detail = "error %d, expected %s" % (got, restart_expected_text(expected))
            return False, "NOT CAUGHT %s: test-restart.sql %s" % (label, detail)
        code, out = run_events(args)
        fails = [line for line in out.splitlines() if line.startswith("FAIL ")]
        sql_code, sql_out = run_sql(runner, [TEST])
        alone = "passes, because it makes no real event" if sql_code == 0 and "ALL CASES PASSED" in sql_out else "fails: %s" % (sql_failure(sql_out),)
        if code != 0 and any(line[5:].startswith(expected) for line in fails):
            return True, "CAUGHT %s: test_events.py FAIL %s ... | test.sql alone %s" % (label, expected, alone)
        # A plant that is not applicable here must pass its own run, as the control does.
        note = not_applicable(number, notes + build_notes(out))
        if note and code == 0 and not fails:
            return True, "NOT APPLICABLE ON THIS BUILD %s: test_events.py exit %d, and %s | test.sql alone %s" % (label, code, note, alone)
        return False, "NOT CAUGHT %s: test_events.py exit %d: %s | test.sql alone %s" % (label, code, " | ".join(fails)[:400] or out.strip()[-300:], alone)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def finish_run(runner, folder):
    """Put the real install.sql back, then remove the temporary folder. (ok, line).

    The reinstall comes first and the folder removal ignores its errors: another program that
    holds a file in the folder must not stop the real reader from going back in (#496).
    """
    problem = install(runner, INSTALL)
    shutil.rmtree(folder, ignore_errors=True)
    if problem:
        return False, "FAIL reinstall of the real install.sql: " + problem
    return True, "PASS reinstall of the real install.sql"


def self_test():
    """Feed the judging code stub outputs, with no server: each must give the verdict named.

    The stubs stand in for install, test.sql and test_events.py, so this checks how the
    harness reads their outputs, not the tests themselves. Returns 0 when every check holds.
    """
    global run_sql, run_events, install, run_limited
    saved = (run_sql, run_events, install)
    real_limited = run_limited
    with open(INSTALL) as handle:
        source = handle.read()
    by_number = {plant[0]: plant for plant in PLANTS}
    events_note = "NOTE build 16.0.0.0 " + NOT_APPLICABLE[14] + ", so plants 14 and 15 are not applicable"
    pushed_note = "NOTE build 16.0.0.0 " + NOT_APPLICABLE[9] + ", so plant 9 is not applicable"
    case_note = "NOTE this server " + NOT_APPLICABLE[64] + ", so a literal .xel also matches .XEL and plants 64 and 65 are not applicable"
    # (name, plant number, test.sql (exit, output), test_events.py (exit, output), notes, verdict start)
    checks = [
        ("a sql plant failing in its own case and number is caught", 21, (1, "FAILED in case 13: error 51134: x"), (0, ""), [], "CAUGHT "),
        ("a sql plant failing in its own case with another number is not caught", 21, (1, "FAILED in case 13: error 51130: x"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant failing in another case with its number is not caught", 21, (1, "FAILED in case 12: error 51134: x"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant whose test passes is not caught", 21, (0, "ALL CASES PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant whose test crashes with no failed case is not caught", 21, (1, "Sqlcmd: Error: lost connection"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant with its number but exit 0 is not caught", 21, (0, "FAILED in case 13: error 51134: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 4 caught by any of its three pairs", 4, (1, "FAILED in case 7: error 51077: x"), (0, ""), [], "CAUGHT "),
        ("plant 4 in a pair that is not its own is not caught", 4, (1, "FAILED in case 8: error 51077: x"), (0, ""), [], "NOT CAUGHT "),
        ("an events plant with its FAIL line is caught", 14, (0, "ALL CASES PASSED"), (1, "FAIL the deadlock part is error: x"), [], "CAUGHT "),
        ("an events plant with another FAIL line is not caught", 14, (0, "ALL CASES PASSED"), (1, "FAIL the reader did not return the events: x"), [], "NOT CAUGHT "),
        ("an events plant whose test passes with no NOTE is not caught", 14, (0, "ALL CASES PASSED"), (0, "EVENT TEST PASSED"), [], "NOT CAUGHT "),
        ("an events plant whose own run prints its NOTE is not applicable", 14, (0, "ALL CASES PASSED"), (0, "EVENT TEST PASSED\n" + events_note), [], "NOT APPLICABLE ON THIS BUILD "),
        ("an events plant with its NOTE from the control is not applicable", 15, (0, "ALL CASES PASSED"), (0, "EVENT TEST PASSED"), [events_note], "NOT APPLICABLE ON THIS BUILD "),
        ("a not applicable plant whose own run fails another check is not caught", 9, (0, "ALL CASES PASSED"), (1, "FAIL the window after the events is not empty with no events in both parts: x\n" + pushed_note), [], "NOT CAUGHT "),
        ("a not applicable plant whose own run exits 1 with no FAIL line is not caught", 14, (0, "ALL CASES PASSED"), (1, "cleanup failed\n" + events_note), [], "NOT CAUGHT "),
        ("an events plant with the NOTE of another plant is not caught", 14, (0, "ALL CASES PASSED"), (0, "EVENT TEST PASSED\n" + pushed_note), [], "NOT CAUGHT "),
        ("a sql plant is never made not applicable by a NOTE", 21, (0, "ALL CASES PASSED"), (0, ""), [events_note, pushed_note], "NOT CAUGHT "),
        ("a sql plant of another number is not made not applicable by the NOTE of test.sql", 21, (0, case_note + "\nALL CASES PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant whose test.sql passes with its NOTE is not applicable", 64, (0, case_note + "\nALL CASES PASSED"), (0, ""), [], "NOT APPLICABLE ON THIS BUILD "),
        ("a sql plant whose test.sql passes with no NOTE is not caught", 64, (0, "ALL CASES PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant whose test.sql fails in another case with its NOTE is not caught", 64, (1, case_note + "\nFAILED in case 27: error 51262: x"), (0, ""), [], "NOT CAUGHT "),
        ("a sql plant is not made not applicable by a NOTE of test_events.py", 64, (0, "ALL CASES PASSED"), (0, ""), [case_note], "NOT CAUGHT "),
        ("a sql plant failing in its own case and number is caught on a server with the NOTE too", 64, (1, case_note + "\nFAILED in case 29: error 51267: x"), (0, ""), [], "CAUGHT "),
        ("plant 85 is caught by the AUS Eastern copy, which catches it in northern winter", 85, (1, "FAILED in case 25: error 51278: x"), (0, ""), [], "CAUGHT "),
        ("plant 85 is caught by the first W. Europe copy, which catches it in northern summer", 85, (1, "FAILED in case 25: error 51275: x"), (0, ""), [], "CAUGHT "),
        ("plant 85 is not caught by the copy that only plant 84 is meant for", 85, (1, "FAILED in case 25: error 51277: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 84 is caught by the spring copy and not by the autumn copy", 84, (1, "FAILED in case 25: error 51275: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 84 failing in the spring copy is caught", 84, (1, "FAILED in case 25: error 51277: x"), (0, ""), [], "CAUGHT "),
        ("a restart plant failing with the error of its own check is caught", 86, (1, "Msg 51209, Level 16, State 1, Server x, Line 650\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("a restart plant failing with the error of another check is not caught", 86, (1, "Msg 51207, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "NOT CAUGHT "),
        ("a restart plant whose test passes is not caught", 86, (0, "RESTART TEST PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("a restart plant whose test crashes with no error number is not caught", 86, (1, "Sqlcmd: Error: lost connection"), (0, ""), [], "NOT CAUGHT "),
        ("a restart plant with its error number but exit 0 is not caught", 86, (0, "Msg 51209, Level 16, State 1, Server x, Line 650"), (0, ""), [], "NOT CAUGHT "),
        ("plant 86 is caught by restart 1c where the first pass has the bound of 1500 ms (#196)", 86, (1, "Msg 51213, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("plant 86 is not caught by the copy of restart 1d", 86, (1, "Msg 51214, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 87 is caught by restart 1c", 87, (1, "Msg 51213, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("plant 87 is not caught by restart 1b, which the reader passes", 87, (1, "Msg 51209, Level 16, State 1, Server x, Line 650\nrestart: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 87 whose test passes is not caught", 87, (0, "RESTART TEST PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("plant 88 is caught by the copy of restart 1d", 88, (1, "Msg 51214, Level 16, State 1, Server x, Line 800\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("plant 88 is not caught by restart 1c", 88, (1, "Msg 51213, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 89 is caught by the copy of restart 1d", 89, (1, "Msg 51214, Level 16, State 1, Server x, Line 800\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("plant 89 whose test passes is not caught", 89, (0, "RESTART TEST PASSED"), (0, ""), [], "NOT CAUGHT "),
        ("plant 90 is caught by restart 1c2", 90, (1, "Msg 51216, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "CAUGHT "),
        ("plant 90 is not caught by restart 1c, which the reader passes", 90, (1, "Msg 51213, Level 16, State 1, Server x, Line 700\nrestart: x"), (0, ""), [], "NOT CAUGHT "),
        ("plant 91 is caught by restart 1e", 91, (1, "Msg 51217, Level 16, State 1, Server x, Line 800\nrestart: x"), (0, ""), [], "CAUGHT "),
    ]
    folder = tempfile.mkdtemp(prefix="oer-self-test-")
    failures = 0
    try:
        for name, number, sql_result, events_result, notes, verdict in checks:
            run_sql = lambda runner, files, result=sql_result: result
            run_events = lambda args, result=events_result: result
            install = lambda runner, path: None
            ok, line = run_plant(None, [], folder, source, by_number[number], list(notes))
            held = line.startswith(verdict) and ok == (not verdict.startswith("NOT CAUGHT"))
            failures += 0 if held else 1
            print(("PASS " if held else "FAIL ") + name + " | " + line[:160])
        install = lambda runner, path: "install failed (exit 1): Msg 102"
        ok, line = run_plant(None, [], folder, source, by_number[21], [])
        held = not ok and line.startswith("NOT CAUGHT ") and "install failed" in line
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a plant whose copy does not install is not caught | " + line[:160])
        install = lambda runner, path: None
        broken = by_number[21][:2] + ("text that is not in install.sql",) + by_number[21][3:]
        ok, line = run_plant(None, [], folder, source, broken, [])
        held = not ok and line.startswith("NOT PLANTED ")
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a plant whose text is not in install.sql is not planted | " + line[:160])
        wrong = [plant for plant in PLANTS if source.count(plant[2]) != plant[4]]
        for plant in wrong:
            print("FAIL plant %d: its text occurs %d times in install.sql, expected %d" % (plant[0], source.count(plant[2]), plant[4]))
        if not wrong:
            print("PASS every plant's text occurs in install.sql as often as its entry says")
        failures += len(wrong)
        # The NOT APPLICABLE logic of plant 82 reads a NOTE line of test.sql by its text: a change to that line
        # that the plant table does not follow would make the plant fail on a build that ignores or misreads the bound
        with open(TEST) as handle:
            test_lines = handle.read().splitlines()
        marker_lines = [line for line in test_lines if "NOTE case 31" in line and NOT_APPLICABLE[82] in line]
        held = len(marker_lines) == 1
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "the NOTE line of case 31 in test.sql holds the text plant 82 reads as not applicable | lines with the text %d" % len(marker_lines))
        left = os.listdir(folder)
        if left:
            failures += 1
            print("FAIL planted copies left in the temporary folder: " + ", ".join(left))

        # A folder that cannot be removed, because a file in it is held, must not stop the reinstall
        steps = []
        install = lambda runner, path: steps.append("reinstall") or None
        held_folder = tempfile.mkdtemp(prefix="oer-self-test-held-")
        with open(os.path.join(held_folder, "held.txt"), "w") as handle:
            handle.write("held")
        real_rmtree = shutil.rmtree

        def held_rmtree(path, ignore_errors=False):
            if not ignore_errors:
                raise OSError("a file in the folder is held by another program")
            steps.append("removal failed quietly")

        shutil.rmtree = held_rmtree
        try:
            try:
                ok, line = finish_run([], held_folder)
                held = ok and steps[:1] == ["reinstall"] and line.startswith("PASS reinstall")
            except OSError:
                held = False
        finally:
            shutil.rmtree = real_rmtree
            shutil.rmtree(held_folder, ignore_errors=True)
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a folder that cannot be removed does not stop the reinstall of the real install.sql | steps %s" % steps)

        # A call that never returns is cut off, with exit 124 and a line that says so
        code, out = saved[0]([sys.executable, "-c", "import time; time.sleep(30)", "{files}"], ["x"], 1)
        held = code == 124 and out.startswith("timed out after 1 seconds")
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a call over its time limit is cut off with exit 124 | " + out[:100])

        # The plant file removal in run_plant must not raise: a held file must not hide the verdict (#496)
        real_remove = os.remove

        def held_remove(path):
            raise OSError("the file is held by another program")

        run_sql = lambda runner, files: (1, "FAILED in case 13: error 51134: x")
        install = lambda runner, path: None
        os.remove = held_remove
        try:
            try:
                ok, line = run_plant(None, [], folder, source, by_number[21], [])
                held = ok and line.startswith("CAUGHT ")
            except OSError:
                held = False
        finally:
            os.remove = real_remove
        for name in os.listdir(folder):
            real_remove(os.path.join(folder, name))
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a plant file that cannot be removed does not hide the verdict | " + (line[:100] if held else "it raised or gave no CAUGHT"))

        # The test_events.py call has a time limit (#496)
        limits = []
        run_limited = lambda argv, seconds: limits.append(seconds) or (0, "")
        try:
            saved[1](argparse.Namespace(events_runner=None, server="x", wait_seconds=7))
        finally:
            run_limited = real_limited
        held = len(limits) == 1 and isinstance(limits[0], int) and limits[0] > 7
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "the test_events.py call goes through the time limit | limits %s" % limits)

        # The plant file is written inside the try that removes it: a write that fails halfway leaves no file (#496)
        real_open = open

        class FailingHandle:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()
                return False

            def write(self, text):
                raise OSError("the disk is full")

        def failing_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if str(path).endswith("install_plant_21.sql") and args[:1] == ("w",):
                return FailingHandle(handle)
            return handle

        builtins.open = failing_open
        try:
            try:
                run_plant(None, [], folder, source, by_number[21], [])
            except OSError:
                pass
        finally:
            builtins.open = real_open
        left = os.listdir(folder)
        held = not left
        for name in left:
            real_remove(os.path.join(folder, name))
        failures += 0 if held else 1
        print(("PASS " if held else "FAIL ") + "a plant file whose write fails is removed | left %s" % left)
    finally:
        run_sql, run_events, install = saved
        run_limited = real_limited
        if not os.listdir(folder):
            os.rmdir(folder)
    print("SELF TEST PASSED" if failures == 0 else "SELF TEST FAILED, %d check(s)" % failures)
    return 0 if failures == 0 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=os.environ.get("OVERNIGHT_EVENTS_SERVER"), help="server name for sqlcmd -S (or OVERNIGHT_EVENTS_SERVER)")
    parser.add_argument("--sql-runner", help="command that runs SQL files, with {files} in it, instead of sqlcmd -E")
    parser.add_argument("--events-runner", default=os.environ.get("OVERNIGHT_EVENTS_RUNNER"), help="passed on to test_events.py as --runner")
    parser.add_argument("--plant", action="append", help="control or a plant number; give it more than once to run more; the default is all")
    parser.add_argument("--wait-seconds", type=int, default=240, help="passed on to test_events.py")
    parser.add_argument("--list", action="store_true", help="print the plants and stop")
    parser.add_argument("--self-test", action="store_true", help="check how the harness judges stub outputs, with no server, and stop")
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    if args.list:
        for number, defect, _, _, _, kind, expected in PLANTS:
            if kind == "sql":
                how = "test.sql " + sql_expected_text(expected)
            elif kind == "restart":
                how = "test-restart.sql error " + restart_expected_text(expected)
            else:
                how = "test_events.py: " + expected
            if number in NOT_APPLICABLE:
                how += " (not applicable on a build that " + NOT_APPLICABLE[number] + ")"
            print("%d. %s | caught by %s" % (number, defect, how))
        return 0
    if args.sql_runner:
        runner = shlex.split(args.sql_runner)
        if not any("{files}" in part for part in runner):
            print("--sql-runner must contain {files}")
            return 2
    elif args.server:
        runner = ["sqlcmd", "-S", args.server, "-d", "AgentWorkflowsLab", "-E", "-b", "-i", "{files}"]
    else:
        print("give --server (or OVERNIGHT_EVENTS_SERVER), or --sql-runner and --events-runner")
        return 2
    if not args.server and not args.events_runner:
        print("give --events-runner (or OVERNIGHT_EVENTS_RUNNER) with --sql-runner, or --server")
        return 2
    numbers = {str(plant[0]): plant for plant in PLANTS}
    chosen = args.plant or ["control"] + sorted(numbers, key=int)
    unknown = [name for name in chosen if name != "control" and name not in numbers]
    if unknown:
        print("unknown plant: " + ", ".join(unknown) + " (use control or 1 to %d)" % len(PLANTS))
        return 2

    with open(INSTALL) as handle:
        source = handle.read()
    folder = tempfile.mkdtemp(prefix="oer-plants-")
    results = []
    notes = []
    all_ok = True
    try:
        for name in chosen:
            if name == "control":
                ok, lines = run_control(args, runner, notes)
            else:
                ok, line = run_plant(args, runner, folder, source, numbers[name], notes)
                lines = [line]
            results += lines
            all_ok = all_ok and ok
            print("\n".join(lines), flush=True)
    finally:
        reinstalled, line = finish_run(runner, folder)
        all_ok = all_ok and reinstalled
        results.append(line)
    print("")
    for line in results:
        print(line)
    skipped = sum(1 for line in results if line.startswith("NOT APPLICABLE ON THIS BUILD "))
    print(("PLANT RUN PASSED" if all_ok else "PLANT RUN FAILED") + (", %d NOT APPLICABLE ON THIS BUILD" % skipped if skipped else ""))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
