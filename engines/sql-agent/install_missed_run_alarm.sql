/*
    _    _
   / \  | | __ _ _ __ _ __ ___
  / _ \ | |/ _` | '__| '_ ` _ \
 / ___ \| | (_| | |  | | | | | |
/_/   \_\_|\__,_|_|  |_| |_| |_|

Copyright 2026 Darling Data, LLC

missed-run-alarm job: runs engines/sql-agent/run_alarm.py from a SQL Server Agent job.

The job has one CmdExec step. When the step exits with 1, the job fails, and that failure
is the alarm: it is in the job history and, with the setting below, in the Windows
Application log. Nothing is sent through the workflow engine that the job watches.

Run this script in AgentWorkflowsLab, on the instance whose Agent runs the job, as a member
of sysadmin: only sysadmin can make a proxy, and the job is owned by sa. It is safe to run
again: a job, a proxy or a credential that exists is updated, not made twice, a job that
lost its step or its server gets them back, and the job history is kept. The schedule is
made once and then left alone, so a schedule that someone changed by hand stays changed.
A rerun does not change whether the job is enabled, and says so when the job or the schedule is
disabled. The script stops, before it changes anything, when a job of this name exists that is not
owned by sa, has a step other than step 1, does not start at step 1 or deletes itself (50114), when
a schedule of this name exists that is not attached to the job or is owned by a login that is not
a member of sysadmin (50115: drop or rename it, it may be one that an earlier run made and left,
then run again), when alarm_folder makes the step output
path longer than the 200 characters that msdb keeps (50117), and when the proxy login is disabled
(50116).

    sqlcmd -S <server> -d AgentWorkflowsLab -E -b -i install_missed_run_alarm.sql ^
        -v python_path="C:\Program Files\Python312\python.exe" alarm_folder="C:\ProgramData\AlarmHost" proxy_account="none"

With a proxy, install through install_missed_run_alarm.ps1 (next to this file): it asks for the
password, refuses an empty one, and hands it to sqlcmd through the environment only.

python_path     the python.exe that runs the step (Python 3.10 or later)
alarm_folder    the folder that holds run_alarm.py, alarm.py, alarm-host.json and schedules.json.
                The step writes its files in the subfolder state, which must exist. Lock the folder
                first, so that only the account that runs the step, SYSTEM and administrators can
                change it, and keep it and Python off a drive root: the README, Install step 2.
                run_alarm.py refuses to run when another account can change these files.
proxy_account   a Windows account (DOMAIN\name or MACHINE\name) that already exists, or the
                word none, or the word remove. None means no proxy, and stops when the step
                already has one, so a rerun copied from the example does not move the step
                back to the Agent service account. Remove takes the proxy off on purpose.
                It is never empty, because an empty identity is a syntax error in the
                credential batch below.
proxy_password  the password of that account. Not needed with none or remove, except that the ODBC
                sqlcmd stops on a variable that is set nowhere, so set it to any text then. With a proxy, set it in
                the environment of the sqlcmd session and never on the command line: a value given
                with -v wins over the environment, so an empty one there becomes the secret. It may
                not hold a single quote. The script does not check that it is set: a check in the
                script would put the password in the text of its own statement, where an Extended
                Events session that records batch text holds it. The check is a step before sqlcmd
                that stops when the variable is empty or not set, because the Go sqlcmd (v1.9.0)
                leaves the name of an unset variable in the text, and the credential would get
                that text as its secret, so the install would report success and every run of the
                job would fail at the proxy logon. install_missed_run_alarm.ps1 is that step. In a
                command prompt, with no wrapper, put this on its own line before sqlcmd:
                    if not defined proxy_password (echo Set proxy_password first & exit /b 1)
                It appears in one batch only, the one that holds
                CREATE CREDENTIAL or ALTER CREDENTIAL. The engine keeps that batch out of the
                plan cache and the query statistics. An Extended Events session or a trace
                that records batch text may see it, so run this script when none does,
                or change the password of the account afterwards.

With proxy_account none or remove, the step runs as the Agent service account, which is a
member of sysadmin: the alarm and everything it starts has every right on the instance. With
a proxy, the step runs as the proxy account, and the script gives that account's login
EXECUTE on dbo.run_ledger_read_runs through the role run_ledger_reader, and nothing else. The
script never creates a Windows account. It stops when the login is in sysadmin or any other
server role, or holds CONTROL SERVER or any other server right that public does not hold,
or can impersonate another login, or can ALTER another login (it could reset that login's password), or can ALTER, CONTROL or take ownership of a user-defined server role, also
through a Windows group: it reads those rights by running as the account. When it cannot run
as the account it stops with 50112. The account needs "Log on as a batch job", read access to alarm_folder, and modify access to the
subfolder state only.

Objects:
    job         missed-run-alarm, one CmdExec step
    schedule    missed-run-alarm hourly: every hour at minute 10
    proxy       missed_run_alarm, only when proxy_account is a Windows account
    credential  missed_run_alarm_credential, only when proxy_account is a Windows account
*/

:on error exit

SET NOCOUNT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

/*
The checks. Each one stops the script with a message that says what to fix.
*/
IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.dm_server_services AS dss
    WHERE dss.servicename LIKE N'SQL Server Agent%'
    AND   dss.status_desc = N'Running'
)
BEGIN
    THROW 50101, N'SQL Server Agent is not running. Start it, then run this script again.', 1;
END;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.syssubsystems AS ss
    WHERE ss.subsystem = N'CmdExec'
)
BEGIN
    THROW 50102, N'This instance has no CmdExec job step type, so the job cannot run a program. Use the Task Scheduler fallback in engines/sql-agent/README.md.', 1;
END;

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    THROW 50103, N'This script runs only in the database AgentWorkflowsLab. Connect with -d AgentWorkflowsLab.', 1;
END;

IF OBJECT_ID(N'dbo.run_ledger_read_runs', N'P') IS NULL
BEGIN
    THROW 50104, N'dbo.run_ledger_read_runs does not exist in this database. Run components/run-ledger/install.sql first.', 1;
END;

/*
A variable that is not set leaves its own reference text in the script with the Go sqlcmd, so each second
compare, split in two pieces so that sqlcmd does not read it as a reference, catches that case. Without
it the job step is made with that text in its command, and fails on every run.
*/
IF N'$(python_path)' = N''
OR N'$(python_path)' = N'$' + N'(python_path)'
OR N'$(alarm_folder)' = N''
OR N'$(alarm_folder)' = N'$' + N'(alarm_folder)'
BEGIN
    THROW 50105, N'python_path and alarm_folder are both required, and each needs a value that is not empty.', 1;
END;

/*
The step writes its output to alarm_folder\state\job-output.txt, and the column that holds that
path (msdb.dbo.sysjobsteps.output_file_name, and the parameter of sp_add_jobstep) is nvarchar(200).
A longer path would be cut with no error, while the command keeps the full folder, so the output
would go to a file that nobody expects. Stop instead. The length is counted in UTF-16 code units,
as msdb stores them: DATALENGTH / 2. LEN counts a character outside the BMP once under a
supplementary-character (_SC) collation, while the column holds two units for it.
*/
IF DATALENGTH(N'$(alarm_folder)\state\job-output.txt') / 2 > 200
BEGIN
    THROW 50117, N'alarm_folder is too long: the step output path, alarm_folder plus \state\job-output.txt, may hold at most 200 characters (the limit of the output file name of a job step in msdb). Use a shorter folder.', 1;
END;

IF N'$(proxy_account)' = N''
BEGIN
    THROW 50111, N'proxy_account is required: a Windows account, the word none, or the word remove.', 1;
END;

IF N'$(proxy_account)' = N'none'
AND EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysjobs AS j
    JOIN msdb.dbo.sysjobsteps AS js
      ON js.job_id = j.job_id
    WHERE j.name = N'missed-run-alarm'
    AND   js.step_id = 1
    AND   js.proxy_id IS NOT NULL
)
BEGIN
    THROW 50109, N'The job step runs under a proxy, and proxy_account is none, which would move it back to the Agent service account (a member of sysadmin). Run again with the same proxy_account, or set proxy_account to the word remove to take the proxy off.', 1;
END;

/*
A job or a schedule with these names that this script did not make must not be taken over: a login
with only a role in msdb can make them first, and the script would then make that login's job run
as sa. The script's own job has no step but step 1 (or none yet, after a run that stopped half
way), starts at step 1, is never deleted by Agent, and is owned by sa (sid 0x01), so a rerun
passes. The schedule is the one that is attached to the job: only a sysadmin can attach a schedule
to a job that sa owns, so a schedule that a login with only a role in msdb made, and handed to sa,
is not attached and stops here, whoever owns it. A schedule that is attached still stops when its
owner is not a member of sysadmin: an older version of this script attached a schedule of that name
without looking at its owner, so one that a login with only a role in msdb made could be attached
already. A new schedule is made with the owner of the job, not the login that runs the script, so
a rerun by another sysadmin passes, and so does one by a Windows login that is a member of sysadmin
only through a group, which IS_SRVROLEMEMBER answers with NULL. There is one schedule of that name, and the job has no schedule of another
name. A schedule that an earlier run made and did not attach, because it stopped half way, stops
here too. Both checks come before anything is changed.
*/
IF EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = N'missed-run-alarm'
    AND
    (
         j.owner_sid <> 0x01
      OR j.start_step_id <> 1
      OR j.delete_level <> 0
      OR EXISTS
         (
             SELECT
                 1/0
             FROM msdb.dbo.sysjobsteps AS js
             WHERE js.job_id = j.job_id
             AND   js.step_id <> 1
         )
    )
)
BEGIN
    THROW 50114, N'A job named missed-run-alarm already exists and is not the one this script makes: it has a step other than step 1, does not start at step 1, deletes itself, or is not owned by sa. The script does not take it over. Drop or rename that job, then run this script again.', 1;
END;

IF EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = N'missed-run-alarm hourly'
    AND   NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobschedules AS jsc
        JOIN msdb.dbo.sysjobs AS j
          ON j.job_id = jsc.job_id
        WHERE jsc.schedule_id = s.schedule_id
        AND   j.name = N'missed-run-alarm'
    )
)
OR
(
    SELECT
        COUNT_BIG(*)
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = N'missed-run-alarm hourly'
) > 1
OR EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = N'missed-run-alarm hourly'
    AND   ISNULL(IS_SRVROLEMEMBER(N'sysadmin', SUSER_SNAME(s.owner_sid)), 0) <> 1
)
OR EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysjobs AS j
    JOIN msdb.dbo.sysjobschedules AS jsc
      ON jsc.job_id = j.job_id
    JOIN msdb.dbo.sysschedules AS s
      ON s.schedule_id = jsc.schedule_id
    WHERE j.name = N'missed-run-alarm'
    AND   s.name <> N'missed-run-alarm hourly'
)
BEGIN
    THROW 50115, N'A schedule named missed-run-alarm hourly exists that is not attached to the job missed-run-alarm, or exists more than once, or is owned by a login that is not a member of sysadmin, or the job missed-run-alarm has a schedule of another name. The script does not attach or take over a schedule it did not attach itself. The schedule may be one this script made, when an earlier run stopped half way, so check it first. Drop or rename that schedule, or detach the other schedule from the job, then run this script again.', 1;
END;

/*
Python is a prerequisite that this script cannot install. A path that does not exist is a
warning, not a stop, so the job can be made first and the host finished after. Until the
file is there, each run of the job fails, and the failure is in the job history.
*/
DECLARE
    @python_exists integer = 0,
    @folder_exists integer = 0;

BEGIN TRY
    EXECUTE master.dbo.xp_fileexist N'$(python_path)', @python_exists OUTPUT;
    EXECUTE master.dbo.xp_fileexist N'$(alarm_folder)\run_alarm.py', @folder_exists OUTPUT;
END TRY
BEGIN CATCH
    RAISERROR(N'Warning: this login cannot check whether python_path and run_alarm.py exist.', 0, 1) WITH NOWAIT;

    SELECT
        @python_exists = 1,
        @folder_exists = 1;
END CATCH;

IF @python_exists = 0
BEGIN
    RAISERROR(N'Warning: python_path does not exist on this host. The job fails until Python 3.10 or later is installed there.', 0, 1) WITH NOWAIT;
END;

IF @folder_exists = 0
BEGIN
    RAISERROR(N'Warning: run_alarm.py is not in alarm_folder. The job fails until the files are copied there.', 0, 1) WITH NOWAIT;
END;
GO

/*
The proxy, part 1: a login and a database user for the proxy account in run_ledger_reader
only. This batch holds no password. With proxy_account none or remove, none of this runs.
*/
DECLARE
    @proxy_account sysname = N'$(proxy_account)',
    @sql nvarchar(max) = N'',
    @message nvarchar(2048) = N'',
    @is_sysadmin integer = NULL,
    @has_control integer = NULL,
    @other_roles bigint = NULL,
    @other_rights bigint = NULL,
    @right_names nvarchar(max) = NULL,
    @impersonable bigint = NULL,
    @alterable_roles bigint = NULL,
    @made_login bit = 0,
    @caught_message nvarchar(4000) = NULL,
    @revert_passes integer = 0,
    @revert_error nvarchar(4000) = NULL;

IF @proxy_account NOT IN (N'none', N'remove')
BEGIN
    IF DATABASE_PRINCIPAL_ID(N'run_ledger_reader') IS NULL
    BEGIN
        THROW 50107, N'The role run_ledger_reader does not exist. Run components/run-ledger/install.sql first.', 1;
    END;

    /*
    From the login to the last stop of the rights check, an error ends in the CATCH at the
    end of this block, which drops the login when this run made it, so a refused account
    does not keep a login, and then rethrows the same error. The user and the role member
    come after the block, so the drop never meets a user.
    */
    BEGIN TRY
        /*
        The login is made from the Windows account. A name that is not a Windows account
        fails here with the engine's own error. The script makes no Windows account.
        */
        IF SUSER_ID(@proxy_account) IS NULL
        BEGIN
            SELECT
                @sql =
                    N'CREATE LOGIN ' +
                    QUOTENAME(@proxy_account) +
                    N' FROM WINDOWS;';

            EXECUTE sys.sp_executesql
                @sql;

            SELECT
                @made_login = 1;
        END;

        /*
        A login that someone disabled cannot connect, so each run of the step would fail at its
        first connection and nothing in the install would say so. The script never enables a
        login that someone disabled. A login made just above is enabled, so this stops only a
        login that existed. The stop goes through the CATCH below, which rethrows it.
        */
        IF EXISTS
        (
            SELECT
                1/0
            FROM sys.server_principals AS sp
            WHERE sp.principal_id = SUSER_ID(@proxy_account)
            AND   sp.is_disabled = 1
        )
        BEGIN
            SELECT
                @message =
                    N'The login ' +
                    QUOTENAME(@proxy_account) +
                    N' is disabled, so the proxy account could not connect and every run of the job would fail. The script does not enable a login that someone disabled. Enable the login, or use another account.';

            THROW 50116, @message, 1;
        END;

        /*
        The proxy is for a Windows account. A name without a domain that is also the name of a SQL
        login finds that login, and the rights check below would then read the rights of a login
        that the credential does not name. Only a login of type U (a Windows user) goes on. The
        stop goes through the CATCH below, which rethrows it.
        */
        IF EXISTS
        (
            SELECT
                1/0
            FROM sys.server_principals AS sp
            WHERE sp.principal_id = SUSER_ID(@proxy_account)
            AND   sp.type <> N'U'
        )
        BEGIN
            SELECT
                @message =
                    N'The login ' +
                    QUOTENAME(@proxy_account) +
                    N' is not a Windows user login (it is a SQL login, a Windows group, or another kind of login). The proxy account must be a Windows account, written as DOMAIN\user. Use another account.';

            THROW 50120, @message, 1;
        END;

        /*
        The rights are read as the account itself. IS_SRVROLEMEMBER with a login name, and the
        rows of sys.server_role_members and sys.server_permissions, see only what the login holds
        in its own name, so a right that comes through a Windows group would pass. Under
        EXECUTE AS LOGIN the engine counts the groups. The account has no user in this database
        yet, and a login with no user here cannot run anything here, so the batch that becomes the
        account runs in master, where guest always exists. Each result comes back in an output
        variable, the batch reverts, and only then is anything thrown, so a stop never leaves the
        script running as the account. When the script cannot become the account, or a check gives
        no answer, it cannot see the rights, and it stops.

        HAS_PERMS_BY_NAME takes the name of the securable as a multi-part name, so each name goes in
        through QUOTENAME. A login or role with a dot in its name (a Windows login such as DOMAIN\first.last)
        answers 0 when the name is not quoted, so a right on it was never counted. A check that gives
        no answer counts as a right, so it stops the script, the same as a right found: ISNULL(..., 1).
        */
        SELECT
            @sql =
                N'
                DECLARE
                    @counted TABLE
                (
                    permission_name nvarchar(128) NOT NULL
                );

                EXECUTE AS LOGIN = @account;

                BEGIN TRY
                    INSERT
                        @counted
                    (
                        permission_name
                    )
                    SELECT
                        mp.permission_name
                    FROM sys.fn_my_permissions(NULL, N''SERVER'') AS mp
                    WHERE mp.permission_name <> N''CONNECT SQL''
                    AND   NOT EXISTS
                    (
                        SELECT
                            1/0
                        FROM sys.server_permissions AS sp
                        WHERE sp.class = 100
                        AND   sp.grantee_principal_id = SUSER_ID(N''public'')
                        AND   sp.state IN (N''G'', N''W'')
                        AND   sp.permission_name = mp.permission_name COLLATE DATABASE_DEFAULT
                    );

                    SELECT
                        @is_sysadmin = IS_SRVROLEMEMBER(N''sysadmin''),
                        @has_control = HAS_PERMS_BY_NAME(NULL, NULL, N''CONTROL SERVER''),
                        @other_roles =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.login_token AS lt
                            WHERE lt.type = N''SERVER ROLE''
                            AND   lt.name <> N''public''
                        ),
                        @other_rights =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM @counted AS c
                        ),
                        @right_names =
                        STUFF
                        (
                            (
                                SELECT
                                    N'', '' + c.permission_name
                                FROM @counted AS c
                                ORDER BY
                                    c.permission_name
                                FOR XML
                                    PATH(N''''),
                                    TYPE
                            ).value(N''.'', N''nvarchar(max)''),
                            1,
                            2,
                            N''''
                        ),
                        @impersonable =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.server_principals AS p
                            WHERE p.type <> N''R''
                            AND   p.principal_id <> SUSER_ID()
                            AND
                            (
                                ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''IMPERSONATE''), 1) = 1
                                OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''LOGIN'', N''ALTER''), 1) = 1
                            )
                        ),
                        @alterable_roles =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.server_principals AS r
                            WHERE r.type = N''R''
                            AND   r.is_fixed_role = 0
                            AND   r.name <> N''public''
                            AND
                            (
                                ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''SERVER ROLE'', N''ALTER''), 1) = 1
                                OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''SERVER ROLE'', N''TAKE OWNERSHIP''), 1) = 1
                            )
                        );

                    REVERT;
                END TRY
                BEGIN CATCH
                    REVERT;

                    THROW;
                END CATCH;
                ';

        BEGIN TRY
            EXECUTE master.sys.sp_executesql
                @sql,
                N'@account sysname, @is_sysadmin integer OUTPUT, @has_control integer OUTPUT, @other_roles bigint OUTPUT, @other_rights bigint OUTPUT, @right_names nvarchar(max) OUTPUT, @impersonable bigint OUTPUT, @alterable_roles bigint OUTPUT',
                @account = @proxy_account,
                @is_sysadmin = @is_sysadmin OUTPUT,
                @has_control = @has_control OUTPUT,
                @other_roles = @other_roles OUTPUT,
                @other_rights = @other_rights OUTPUT,
                @right_names = @right_names OUTPUT,
                @impersonable = @impersonable OUTPUT,
                @alterable_roles = @alterable_roles OUTPUT;

            IF @is_sysadmin IS NULL
            OR @has_control IS NULL
            OR @other_roles IS NULL
            OR @other_rights IS NULL
            OR @impersonable IS NULL
            OR @alterable_roles IS NULL
            BEGIN
                THROW 50112, N'A check of the account returned no answer.', 1;
            END;
        END TRY
        BEGIN CATCH
            SELECT
                @message =
                    N'The script could not see the rights of ' +
                    @proxy_account +
                    N', so it cannot tell whether the account holds more than the alarm needs. The engine said: ' +
                    ERROR_MESSAGE();

            THROW 50112, @message, 1;
        END CATCH;

        IF @is_sysadmin = 1
        BEGIN
            THROW 50108, N'The proxy account is a member of sysadmin, so a proxy would add no protection. Use an account with no server role.', 1;
        END;

        /*
        Any other fixed or user server role, CONTROL SERVER, and any server right that public does
        not hold, give the proxy more than the one procedure it needs. IMPERSONATE ANY LOGIN lets
        the account become a sysadmin login, so a right counts even when no role holds it (#54).
        CONNECT SQL is left out: every login holds it in its own name. fn_my_permissions lists
        server-class rights only, and it also lists the rights that a right gives (VIEW SERVER STATE
        gives two more), so when public holds such a right, a plain account counts the rights it gives
        and the text below names them. A right on one login (IMPERSONATE or CONTROL on a sysadmin
        login) has no row there. The count of other logins the account can impersonate closes that
        case, and the count of user-defined server roles that the account can ALTER, or own with TAKE
        OWNERSHIP, closes the same case for a role that holds CONTROL SERVER: the account can add itself
        to it, or take it over with ALTER AUTHORIZATION and then add itself (#54). CONTROL implies both.
        The owner of an empty role counts too, and the script stops, which is the safe direction.
        A right on any other single securable (an endpoint, an availability group, a database) is
        not checked. The count reads every login type except a server role (a Windows or SQL login, a
        group, a login from a certificate or a key, and an external login such as a Microsoft Entra
        one), so a right on any kind of login counts.
        */
        IF @other_roles > 0
        OR @has_control = 1
        OR @other_rights > 0
        OR @impersonable > 0
        OR @alterable_roles > 0
        BEGIN
            SELECT
                @message =
                    N'The proxy account is in a server role, holds CONTROL SERVER, or holds a server right that public does not hold, or can impersonate another login, or can alter or own a user-defined server role, so a proxy would add more rights than the alarm needs. Use an account with no server role, no server right of its own, no right to impersonate a login and no right on a server role. Found: server roles ' +
                    CONVERT(nvarchar(20), @other_roles) +
                    N', CONTROL SERVER ' +
                    CASE
                        WHEN @has_control = 1
                        THEN N'yes'
                        ELSE N'no'
                    END +
                    N', logins it can impersonate ' +
                    CONVERT(nvarchar(20), @impersonable) +
                    N', user-defined server roles it can alter or own ' +
                    CONVERT(nvarchar(20), @alterable_roles) +
                    N', server rights ' +
                    CONVERT(nvarchar(20), @other_rights) +
                    ISNULL(N' (' + @right_names + N')', N'') +
                    N'.';

            THROW 50110, @message, 1;
        END;
    END TRY
    BEGIN CATCH
        /*
        The check batch reverts itself on an error, in its own scope and in master, where it
        became the account. This is the second line of defence: a login cannot be dropped while
        the session runs as the account, so revert first. The loop stops after 8 passes, because
        a REVERT that fails or does nothing would never end it, and a session that is still not
        the original login stops with a clear error. The loop also stops at the first REVERT that
        raises (for example inside an open transaction that the error doomed): another pass would
        raise the same error. THROW with no arguments then raises the error
        that was caught, with its own number and text.
        */
        SELECT
            @caught_message = ERROR_MESSAGE();

        WHILE SUSER_SNAME() <> ORIGINAL_LOGIN()
        AND   @revert_passes < 8
        AND   @revert_error IS NULL
        BEGIN
            SELECT
                @revert_passes = @revert_passes + 1;

            BEGIN TRY
                REVERT;
            END TRY
            BEGIN CATCH
                SELECT
                    @revert_error = ERROR_MESSAGE();
            END CATCH;
        END;

        IF SUSER_SNAME() <> ORIGINAL_LOGIN()
        BEGIN
            SELECT
                @message =
                    N'The script could not stop running as ' +
                    ISNULL(SUSER_SNAME(), N'NULL') +
                    N' (at most 8 tries, and none after an error of REVERT), so it stops here and does not go on. Reconnect and run it again. The error that was caught: ' +
                    ISNULL(@caught_message, N'NULL') +
                    ISNULL(N' The error of REVERT: ' + @revert_error, N'');

            THROW 50113, @message, 1;
        END;

        IF @made_login = 1
        BEGIN
            SELECT
                @sql =
                    N'DROP LOGIN ' +
                    QUOTENAME(@proxy_account) +
                    N';';

            /*
            A login that cannot be dropped (for example it has a live session) stays, and the error
            that matters is the one that was caught, so say which login is left and rethrow that one.
            */
            BEGIN TRY
                EXECUTE sys.sp_executesql
                    @sql;
            END TRY
            BEGIN CATCH
                SELECT
                    @message =
                        N'The login ' +
                        QUOTENAME(@proxy_account) +
                        N' was made by this run and could not be dropped. Drop it by hand.';

                PRINT @message;
            END CATCH;
        END;

        THROW;
    END CATCH;

    IF DATABASE_PRINCIPAL_ID(@proxy_account) IS NULL
    BEGIN
        SELECT
            @sql =
                N'CREATE USER ' +
                QUOTENAME(@proxy_account) +
                N' FOR LOGIN ' +
                QUOTENAME(@proxy_account) +
                N';';

        EXECUTE sys.sp_executesql
            @sql;
    END;

    IF IS_ROLEMEMBER(N'run_ledger_reader', @proxy_account) = 0
    BEGIN
        SELECT
            @sql =
                N'ALTER ROLE run_ledger_reader ADD MEMBER ' +
                QUOTENAME(@proxy_account) +
                N';';

        EXECUTE sys.sp_executesql
            @sql;
    END;
END;
GO

/*
The proxy, part 2: the credential that holds the password. The password appears in this
batch and nowhere else in the script. CREATE CREDENTIAL and ALTER CREDENTIAL are written out
here, not built in a string for sp_executesql, so no other batch holds the password. A
credential that exists gets the new identity and secret, so a rerun after a password change
fixes the proxy. The secret is never printed.

This batch holds no test of the password, on purpose. A test that compares the password with
an empty string puts the password in the text of that IF statement, and an Extended Events
session that records batch text then holds it. So the check that the password is set is a step
before sqlcmd, see proxy_password in the header and the README. The Go sqlcmd leaves the name of an
unset variable in the text, which would become the secret, so that step is not optional.
No comment here may hold the variable in its dollar and bracket form, because sqlcmd puts the
value in there too.
*/
IF N'$(proxy_account)' NOT IN (N'none', N'remove')
BEGIN
    IF EXISTS
    (
        SELECT
            1/0
        FROM sys.credentials AS c
        WHERE c.name = N'missed_run_alarm_credential'
    )
    BEGIN
        ALTER CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'$(proxy_password)';
    END;
    ELSE
    BEGIN
        CREATE CREDENTIAL missed_run_alarm_credential WITH IDENTITY = N'$(proxy_account)', SECRET = N'$(proxy_password)';
    END;
END;
GO

/*
The proxy, part 3: the proxy itself, which may run CmdExec steps.
*/
IF N'$(proxy_account)' NOT IN (N'none', N'remove')
BEGIN
    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysproxies AS p
        WHERE p.name = N'missed_run_alarm'
    )
    BEGIN
        EXECUTE msdb.dbo.sp_add_proxy
            @proxy_name = N'missed_run_alarm',
            @enabled = 1,
            @credential_name = N'missed_run_alarm_credential';
    END;
    ELSE
    BEGIN
        EXECUTE msdb.dbo.sp_update_proxy
            @proxy_name = N'missed_run_alarm',
            @enabled = 1,
            @credential_name = N'missed_run_alarm_credential';
    END;

    /*
    Subsystem 3 is CmdExec.
    */
    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysproxysubsystem AS ps
        JOIN msdb.dbo.sysproxies AS p
          ON p.proxy_id = ps.proxy_id
        WHERE p.name = N'missed_run_alarm'
        AND   ps.subsystem_id = 3
    )
    BEGIN
        EXECUTE msdb.dbo.sp_grant_proxy_to_subsystem
            @proxy_name = N'missed_run_alarm',
            @subsystem_id = 3;
    END;
END;
GO

/*
The job. A new job is enabled and its failure is written to the Windows Application log. A job
that exists keeps its enabled state and its history, and gets the current step and proxy.
A job that lost its step or its server, for example after an earlier run stopped half way,
gets them back. The schedule is made only when it is missing. The step retries nothing: a
failed check is an alarm, and the next hour checks again. -I keeps a file next to
run_alarm.py from taking the place of a module of the standard library.
*/
DECLARE
    @job_name sysname = N'missed-run-alarm',
    @schedule_name sysname = N'missed-run-alarm hourly',
    @proxy_name sysname =
        CASE
            WHEN N'$(proxy_account)' IN (N'none', N'remove')
            THEN N''
            ELSE N'missed_run_alarm'
        END,
    @add_proxy_name sysname =
        CASE
            WHEN N'$(proxy_account)' IN (N'none', N'remove')
            THEN NULL
            ELSE N'missed_run_alarm'
        END,
    @owner sysname = SUSER_SNAME(0x01),
    @command nvarchar(3200) = N'"$(python_path)" -I "$(alarm_folder)\run_alarm.py" --config "$(alarm_folder)\alarm-host.json"',
    @output_file nvarchar(200) = N'$(alarm_folder)\state\job-output.txt',
    @description nvarchar(512) = N'Checks the run ledger for scheduled runs that did not start, did not finish, failed, were late or ran twice. A failure of this job is the alarm.',
    @job_id uniqueidentifier = NULL;

/*
The job is read by its name once, and every call to msdb after that takes it by @job_id. A login
with only a role in msdb can drop a job of this name and make another one between two reads by
name, and a call by name would then change the other job. An error inside a procedure of msdb
does not end a batch by itself, so the TRY ends it: a later call never runs on what a failed call
left. The id of a new job comes from sp_add_job.
*/
BEGIN TRY
    SELECT
        @job_id = j.job_id
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = @job_name;

    IF @job_id IS NULL
    BEGIN
        EXECUTE msdb.dbo.sp_add_job
            @job_name = @job_name,
            @enabled = 1,
            @description = @description,
            @owner_login_name = @owner,
            @notify_level_eventlog = 2,
            @job_id = @job_id OUTPUT;
    END;
    ELSE
    BEGIN
        /*
        The stops at the top of the script ran several batches ago. A login with only a role in msdb
        can make a job of this name in between, and the update below would give that job to sa and
        leave its other steps and schedules in place. So the test of the job is repeated here, on
        the job that was read above and by its id, before anything is changed: a job that is not
        the one this script makes, or that is gone, stops the script.
        */
        IF NOT EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysjobs AS j
            WHERE j.job_id = @job_id
            AND   j.owner_sid = 0x01
            AND   j.start_step_id = 1
            AND   j.delete_level = 0
            AND   NOT EXISTS
                  (
                      SELECT
                          1/0
                      FROM msdb.dbo.sysjobsteps AS js
                      WHERE js.job_id = j.job_id
                      AND   js.step_id <> 1
                  )
        )
        BEGIN
            THROW 50118, N'A job named missed-run-alarm exists that is not the one this script makes: it has a step other than step 1, does not start at step 1, deletes itself, is not owned by sa, or was replaced while this script ran. It was made while this script ran, or after its first checks. The script does not take it over and changed nothing in it. Drop or rename that job, then run this script again.', 1;
        END;

        /*
        An update raises the version number of the job and the modified date, so it runs only
        when a value differs. A rerun with the same values then changes nothing.
        */
        IF EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysjobs AS j
            WHERE j.job_id = @job_id
            AND
            (
                 ISNULL(j.description, N'') <> @description
              OR j.owner_sid <> SUSER_SID(@owner)
              OR j.notify_level_eventlog <> 2
            )
        )
        BEGIN
            EXECUTE msdb.dbo.sp_update_job
                @job_id = @job_id,
                @description = @description,
                @owner_login_name = @owner,
                @notify_level_eventlog = 2;
        END;
    END;

    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobsteps AS js
        WHERE js.job_id = @job_id
        AND   js.step_id = 1
    )
    BEGIN
        /*
        A NULL proxy_name is the Agent service account.
        */
        EXECUTE msdb.dbo.sp_add_jobstep
            @job_id = @job_id,
            @step_id = 1,
            @step_name = N'run_alarm',
            @subsystem = N'CmdExec',
            @command = @command,
            @output_file_name = @output_file,
            @flags = 2,
            @retry_attempts = 0,
            @on_success_action = 1,
            @on_fail_action = 2,
            @proxy_name = @add_proxy_name;
    END;
    ELSE
    BEGIN
        /*
        An empty proxy_name takes the proxy off the step. The check at the top of the script
        stops a rerun that would do it by mistake. Like the job, the step is updated only when
        a value differs.
        */
        IF EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysjobsteps AS js
            LEFT JOIN msdb.dbo.sysproxies AS p
              ON p.proxy_id = js.proxy_id
            WHERE js.job_id = @job_id
            AND   js.step_id = 1
            AND
            (
                 js.subsystem <> N'CmdExec'
              OR js.command <> @command
              OR ISNULL(js.output_file_name, N'') <> @output_file
              OR js.flags <> 2
              OR js.retry_attempts <> 0
              OR js.on_success_action <> 1
              OR js.on_fail_action <> 2
              OR ISNULL(p.name, N'') <> @proxy_name
            )
        )
        BEGIN
            EXECUTE msdb.dbo.sp_update_jobstep
                @job_id = @job_id,
                @step_id = 1,
                @subsystem = N'CmdExec',
                @command = @command,
                @output_file_name = @output_file,
                @flags = 2,
                @retry_attempts = 0,
                @on_success_action = 1,
                @on_fail_action = 2,
                @proxy_name = @proxy_name;
        END;
    END;

    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobservers AS jsv
        WHERE jsv.job_id = @job_id
    )
    BEGIN
        EXECUTE msdb.dbo.sp_add_jobserver
            @job_id = @job_id,
            @server_name = N'(local)';
    END;

    /*
    Every hour at minute 10. Local time does not matter for an hourly run. Freq type 4 is daily,
    sub-day type 8 is hours. The schedule is taken by its id, from the one row of that name (the
    check at the top stopped when it is not attached to the job or exists twice), or from
    sp_add_schedule when it is new, and attached by that id.
    */
    DECLARE
        @schedule_id integer =
        (
            SELECT
                s.schedule_id
            FROM msdb.dbo.sysschedules AS s
            WHERE s.name = @schedule_name
        );

    /*
    The check at the top of the script stopped for a schedule of this name that the job does not
    hold, or that a login outside sysadmin owns, several batches ago. A login with only a role in
    msdb can make one in between, and the attach below would hand it to sa's job by its id. So an
    existing schedule of this name must already be attached to the job and owned by a member of
    sysadmin, or the script stops before it attaches anything. A schedule whose owner is gone has
    no name to ask about, so it stops too.
    */
    IF @schedule_id IS NOT NULL
    AND
    (
        NOT EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysjobschedules AS jsc
            WHERE jsc.job_id = @job_id
            AND   jsc.schedule_id = @schedule_id
        )
        OR NOT EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysschedules AS s
            WHERE s.schedule_id = @schedule_id
            AND   IS_SRVROLEMEMBER(N'sysadmin', SUSER_SNAME(s.owner_sid)) = 1
        )
    )
    BEGIN
        THROW 50119, N'A schedule named missed-run-alarm hourly exists that is not attached to the job missed-run-alarm, or is owned by a login that is not a member of sysadmin. It was made while this script ran, or after its first checks. The script does not attach a schedule it did not attach itself. Drop or rename that schedule, then run this script again.', 1;
    END;

    IF @schedule_id IS NULL
    BEGIN
        EXECUTE msdb.dbo.sp_add_schedule
            @schedule_name = @schedule_name,
            @enabled = 1,
            @freq_type = 4,
            @freq_interval = 1,
            @freq_subday_type = 8,
            @freq_subday_interval = 1,
            @active_start_time = 1000,
            @owner_login_name = @owner,
            @schedule_id = @schedule_id OUTPUT;
    END;

    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobschedules AS js
        WHERE js.job_id = @job_id
        AND   js.schedule_id = @schedule_id
    )
    BEGIN
        EXECUTE msdb.dbo.sp_attach_schedule
            @job_id = @job_id,
            @schedule_id = @schedule_id;
    END;

    /*
    A rerun leaves a disabled job or schedule disabled, on purpose, so say so: nothing runs while
    either one is off.
    */
    IF EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobs AS j
        WHERE j.job_id = @job_id
        AND   j.enabled = 0
    )
    BEGIN
        RAISERROR(N'Warning: the job missed-run-alarm is disabled, so the alarm does not run. A rerun leaves it disabled. Enable it in SQL Server Agent when you want the alarm.', 0, 1) WITH NOWAIT;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysschedules AS s
        WHERE s.schedule_id = @schedule_id
        AND   s.enabled = 0
    )
    BEGIN
        RAISERROR(N'Warning: the schedule missed-run-alarm hourly is disabled, so the job does not start by itself. A rerun leaves it disabled. Enable it in SQL Server Agent when you want the alarm.', 0, 1) WITH NOWAIT;
    END;

    SELECT
        job_name = j.name,
        job_enabled = j.enabled,
        step_proxy = ISNULL(p.name, N'(none: the Agent service account)'),
        schedule = s.name,
        schedule_enabled = s.enabled
    FROM msdb.dbo.sysjobs AS j
    JOIN msdb.dbo.sysjobsteps AS js
      ON js.job_id = j.job_id
    LEFT JOIN msdb.dbo.sysproxies AS p
      ON p.proxy_id = js.proxy_id
    JOIN msdb.dbo.sysjobschedules AS jsc
      ON jsc.job_id = j.job_id
    JOIN msdb.dbo.sysschedules AS s
      ON s.schedule_id = jsc.schedule_id
    WHERE j.job_id = @job_id;
END TRY
BEGIN CATCH
    THROW;
END CATCH;
GO
