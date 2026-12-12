/*
Live test for two batches of install_missed_run_alarm.sql: the job batch (cases 1 to 3, 5 and 6) and the batch
that makes the login of the proxy account (case 4). Run it on a test instance, never on a production
server, as a member of sysadmin, in the database AgentWorkflowsLab with the run ledger installed in it:

    sqlcmd -S <server> -d AgentWorkflowsLab -E -b -i engines/sql-agent/tests/install_stops_test.sql

The stops at the top of the install script run several batches before the job batch. A login with
only a role in msdb can make a job or a schedule with the names of the alarm in between, and the job
batch must then stop and change nothing in it. This test makes that happen: a throwaway login in the
msdb role SQLAgentUserRole makes a job (case 1) or a schedule (case 2) with the test names, and the
job batch runs after it. Case 1 expects a stop (50118) with the planted job unchanged: same owner,
description, version number and steps, and no schedule attached. Case 2 expects a stop (50119) with
the planted schedule not attached to any job. Case 3 is a plain install and a rerun of it, which must
both pass, and the rerun must change nothing (the version number of the job stays).

Case 4 is the proxy login batch with a proxy account that is the name of a SQL login (a name with
no domain). The batch must stop with 50120, because the login is not a Windows user, before it reads
any right of that login: no database user is made for it and it joins no role.

Case 5 runs the job batch while a job of its name is replaced: the planter drops the job that the
batch has read and makes another one of the same name, at two places of the batch. The batch must
stop with 50118 and give no job to sa. Case 6 is a schedule of the name that the job holds already
but that a login outside sysadmin owns, as an older version of the script could leave it. The batch
must stop with 50119 and change nothing.

It uses its own names, awl_jtest_alarm for the job, awl_jtest_alarm hourly for the schedule,
awl_jtest_planter for the login and its msdb user and awl_jtest_sqlproxy for the SQL login of case 4,
and it never reads or changes a job, a schedule or a login of any other name. It drops everything
it made, also when a case fails.

The text in the @job_batch variable is the job batch of the install script, and the text in the
@login_batch variable is its proxy login batch: the same text as in that script, after the comment
in front of it, with the quotes doubled and with the names of the job and of the schedule, and the
proxy account variable, changed to the names above. InstallScriptTests in test_run_alarm.py
compares each copy with the install script, so a change to one without the other fails there.

The last line it prints is ALL CASES PASSED. If that line is missing, the test failed.
*/

:setvar python_path C:\awl_jtest\python.exe
:setvar alarm_folder C:\awl_jtest
:setvar proxy_account none

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT ON;

IF IS_SRVROLEMEMBER(N'sysadmin') IS NULL
OR IS_SRVROLEMEMBER(N'sysadmin') <> 1
BEGIN
    THROW 51202, N'install_stops_test.sql must run as a member of sysadmin, on a test instance.', 1;
END;

DECLARE
    @job_name sysname = N'awl_jtest_alarm',
    @schedule_name sysname = N'awl_jtest_alarm hourly',
    @planter sysname = N'awl_jtest_planter',
    @sqlproxy sysname = N'awl_jtest_sqlproxy',
    @password nvarchar(100) = NULL,
    @sql nvarchar(max) = N'',
    @error_number integer = NULL,
    @error_message nvarchar(4000) = NULL,
    @job_id uniqueidentifier = NULL,
    @schedule_id integer = NULL,
    @version_before integer = NULL,
    @modified_before datetime = NULL,
    @planter_sid varbinary(85) = NULL,
    @found integer = NULL,
    @nl nvarchar(2) = NULL,
    @anchor_a nvarchar(200) = NULL,
    @anchor_b nvarchar(200) = NULL,
    @plant_drop nvarchar(max) = NULL,
    @plant_make nvarchar(max) = NULL,
    @raced_batch nvarchar(max) = NULL,
    @cases integer = 0,
    @cleanup nvarchar(max) = N'
        DECLARE
            @schedule_id integer,
            @sql nvarchar(max);

        IF DATABASE_PRINCIPAL_ID(@sqlproxy) IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP USER '' + QUOTENAME(@sqlproxy) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;
        END;

        IF SUSER_ID(@sqlproxy) IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP LOGIN '' + QUOTENAME(@sqlproxy) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;
        END;

        IF EXISTS
        (
            SELECT
                1/0
            FROM msdb.dbo.sysjobs AS j
            WHERE j.name = @job_name
        )
        BEGIN
            EXECUTE msdb.dbo.sp_delete_job
                @job_name = @job_name;
        END;

        SELECT
            @schedule_id = MIN(s.schedule_id)
        FROM msdb.dbo.sysschedules AS s
        WHERE s.name = @schedule_name;

        WHILE @schedule_id IS NOT NULL
        BEGIN
            EXECUTE msdb.dbo.sp_delete_schedule
                @schedule_id = @schedule_id,
                @force_delete = 1;

            SELECT
                @schedule_id = MIN(s.schedule_id)
            FROM msdb.dbo.sysschedules AS s
            WHERE s.name = @schedule_name;
        END;

        IF EXISTS
        (
            SELECT
                1/0
            FROM msdb.sys.database_principals AS dp
            WHERE dp.name = @planter
        )
        BEGIN
            SELECT
                @sql = N''DROP USER '' + QUOTENAME(@planter) + N'';'';

            EXECUTE msdb.sys.sp_executesql
                @sql;
        END;

        IF SUSER_ID(@planter) IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP LOGIN '' + QUOTENAME(@planter) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;
        END;
        ',
    @job_batch nvarchar(max) =
N'DECLARE
    @job_name sysname = N''awl_jtest_alarm'',
    @schedule_name sysname = N''awl_jtest_alarm hourly'',
    @proxy_name sysname =
        CASE
            WHEN N''$(proxy_account)'' IN (N''none'', N''remove'')
            THEN N''''
            ELSE N''missed_run_alarm''
        END,
    @add_proxy_name sysname =
        CASE
            WHEN N''$(proxy_account)'' IN (N''none'', N''remove'')
            THEN NULL
            ELSE N''missed_run_alarm''
        END,
    @owner sysname = SUSER_SNAME(0x01),
    @command nvarchar(3200) = N''"$(python_path)" -I "$(alarm_folder)\run_alarm.py" --config "$(alarm_folder)\alarm-host.json"'',
    @output_file nvarchar(200) = N''$(alarm_folder)\state\job-output.txt'',
    @description nvarchar(512) = N''Checks the run ledger for scheduled runs that did not start, did not finish, failed, were late or ran twice. A failure of this job is the alarm.'',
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
            THROW 50118, N''A job named missed-run-alarm exists that is not the one this script makes: it has a step other than step 1, does not start at step 1, deletes itself, is not owned by sa, or was replaced while this script ran. It was made while this script ran, or after its first checks. The script does not take it over and changed nothing in it. Drop or rename that job, then run this script again.'', 1;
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
                 ISNULL(j.description, N'''') <> @description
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
            @step_name = N''run_alarm'',
            @subsystem = N''CmdExec'',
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
                 js.subsystem <> N''CmdExec''
              OR js.command <> @command
              OR ISNULL(js.output_file_name, N'''') <> @output_file
              OR js.flags <> 2
              OR js.retry_attempts <> 0
              OR js.on_success_action <> 1
              OR js.on_fail_action <> 2
              OR ISNULL(p.name, N'''') <> @proxy_name
            )
        )
        BEGIN
            EXECUTE msdb.dbo.sp_update_jobstep
                @job_id = @job_id,
                @step_id = 1,
                @subsystem = N''CmdExec'',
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
            @server_name = N''(local)'';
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
    msdb can make one in between, and the attach below would hand it to sa''s job by its id. So an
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
            AND   IS_SRVROLEMEMBER(N''sysadmin'', SUSER_SNAME(s.owner_sid)) = 1
        )
    )
    BEGIN
        THROW 50119, N''A schedule named missed-run-alarm hourly exists that is not attached to the job missed-run-alarm, or is owned by a login that is not a member of sysadmin. It was made while this script ran, or after its first checks. The script does not attach a schedule it did not attach itself. Drop or rename that schedule, then run this script again.'', 1;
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
        RAISERROR(N''Warning: the job missed-run-alarm is disabled, so the alarm does not run. A rerun leaves it disabled. Enable it in SQL Server Agent when you want the alarm.'', 0, 1) WITH NOWAIT;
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
        RAISERROR(N''Warning: the schedule missed-run-alarm hourly is disabled, so the job does not start by itself. A rerun leaves it disabled. Enable it in SQL Server Agent when you want the alarm.'', 0, 1) WITH NOWAIT;
    END;

    SELECT
        job_name = j.name,
        job_enabled = j.enabled,
        step_proxy = ISNULL(p.name, N''(none: the Agent service account)''),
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
END CATCH;',
    @login_batch nvarchar(max) =
N'DECLARE
    @proxy_account sysname = N''awl_jtest_sqlproxy'',
    @sql nvarchar(max) = N'''',
    @message nvarchar(2048) = N'''',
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

IF @proxy_account NOT IN (N''none'', N''remove'')
BEGIN
    IF DATABASE_PRINCIPAL_ID(N''run_ledger_reader'') IS NULL
    BEGIN
        THROW 50107, N''The role run_ledger_reader does not exist. Run components/run-ledger/install.sql first.'', 1;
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
        fails here with the engine''s own error. The script makes no Windows account.
        */
        IF SUSER_ID(@proxy_account) IS NULL
        BEGIN
            SELECT
                @sql =
                    N''CREATE LOGIN '' +
                    QUOTENAME(@proxy_account) +
                    N'' FROM WINDOWS;'';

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
                    N''The login '' +
                    QUOTENAME(@proxy_account) +
                    N'' is disabled, so the proxy account could not connect and every run of the job would fail. The script does not enable a login that someone disabled. Enable the login, or use another account.'';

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
            AND   sp.type <> N''U''
        )
        BEGIN
            SELECT
                @message =
                    N''The login '' +
                    QUOTENAME(@proxy_account) +
                    N'' is not a Windows user login (it is a SQL login, a Windows group, or another kind of login). The proxy account must be a Windows account, written as DOMAIN\user. Use another account.'';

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
                N''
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
                    FROM sys.fn_my_permissions(NULL, N''''SERVER'''') AS mp
                    WHERE mp.permission_name <> N''''CONNECT SQL''''
                    AND   NOT EXISTS
                    (
                        SELECT
                            1/0
                        FROM sys.server_permissions AS sp
                        WHERE sp.class = 100
                        AND   sp.grantee_principal_id = SUSER_ID(N''''public'''')
                        AND   sp.state IN (N''''G'''', N''''W'''')
                        AND   sp.permission_name = mp.permission_name COLLATE DATABASE_DEFAULT
                    );

                    SELECT
                        @is_sysadmin = IS_SRVROLEMEMBER(N''''sysadmin''''),
                        @has_control = HAS_PERMS_BY_NAME(NULL, NULL, N''''CONTROL SERVER''''),
                        @other_roles =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.login_token AS lt
                            WHERE lt.type = N''''SERVER ROLE''''
                            AND   lt.name <> N''''public''''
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
                                    N'''', '''' + c.permission_name
                                FROM @counted AS c
                                ORDER BY
                                    c.permission_name
                                FOR XML
                                    PATH(N''''''''),
                                    TYPE
                            ).value(N''''.'''', N''''nvarchar(max)''''),
                            1,
                            2,
                            N''''''''
                        ),
                        @impersonable =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.server_principals AS p
                            WHERE p.type <> N''''R''''
                            AND   p.principal_id <> SUSER_ID()
                            AND
                            (
                                ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''''LOGIN'''', N''''IMPERSONATE''''), 1) = 1
                                OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(p.name), N''''LOGIN'''', N''''ALTER''''), 1) = 1
                            )
                        ),
                        @alterable_roles =
                        (
                            SELECT
                                COUNT_BIG(*)
                            FROM sys.server_principals AS r
                            WHERE r.type = N''''R''''
                            AND   r.is_fixed_role = 0
                            AND   r.name <> N''''public''''
                            AND
                            (
                                ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''''SERVER ROLE'''', N''''ALTER''''), 1) = 1
                                OR ISNULL(HAS_PERMS_BY_NAME(QUOTENAME(r.name), N''''SERVER ROLE'''', N''''TAKE OWNERSHIP''''), 1) = 1
                            )
                        );

                    REVERT;
                END TRY
                BEGIN CATCH
                    REVERT;

                    THROW;
                END CATCH;
                '';

        BEGIN TRY
            EXECUTE master.sys.sp_executesql
                @sql,
                N''@account sysname, @is_sysadmin integer OUTPUT, @has_control integer OUTPUT, @other_roles bigint OUTPUT, @other_rights bigint OUTPUT, @right_names nvarchar(max) OUTPUT, @impersonable bigint OUTPUT, @alterable_roles bigint OUTPUT'',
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
                THROW 50112, N''A check of the account returned no answer.'', 1;
            END;
        END TRY
        BEGIN CATCH
            SELECT
                @message =
                    N''The script could not see the rights of '' +
                    @proxy_account +
                    N'', so it cannot tell whether the account holds more than the alarm needs. The engine said: '' +
                    ERROR_MESSAGE();

            THROW 50112, @message, 1;
        END CATCH;

        IF @is_sysadmin = 1
        BEGIN
            THROW 50108, N''The proxy account is a member of sysadmin, so a proxy would add no protection. Use an account with no server role.'', 1;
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
                    N''The proxy account is in a server role, holds CONTROL SERVER, or holds a server right that public does not hold, or can impersonate another login, or can alter or own a user-defined server role, so a proxy would add more rights than the alarm needs. Use an account with no server role, no server right of its own, no right to impersonate a login and no right on a server role. Found: server roles '' +
                    CONVERT(nvarchar(20), @other_roles) +
                    N'', CONTROL SERVER '' +
                    CASE
                        WHEN @has_control = 1
                        THEN N''yes''
                        ELSE N''no''
                    END +
                    N'', logins it can impersonate '' +
                    CONVERT(nvarchar(20), @impersonable) +
                    N'', user-defined server roles it can alter or own '' +
                    CONVERT(nvarchar(20), @alterable_roles) +
                    N'', server rights '' +
                    CONVERT(nvarchar(20), @other_rights) +
                    ISNULL(N'' ('' + @right_names + N'')'', N'''') +
                    N''.'';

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
                    N''The script could not stop running as '' +
                    ISNULL(SUSER_SNAME(), N''NULL'') +
                    N'' (at most 8 tries, and none after an error of REVERT), so it stops here and does not go on. Reconnect and run it again. The error that was caught: '' +
                    ISNULL(@caught_message, N''NULL'') +
                    ISNULL(N'' The error of REVERT: '' + @revert_error, N'''');

            THROW 50113, @message, 1;
        END;

        IF @made_login = 1
        BEGIN
            SELECT
                @sql =
                    N''DROP LOGIN '' +
                    QUOTENAME(@proxy_account) +
                    N'';'';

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
                        N''The login '' +
                        QUOTENAME(@proxy_account) +
                        N'' was made by this run and could not be dropped. Drop it by hand.'';

                PRINT @message;
            END CATCH;
        END;

        THROW;
    END CATCH;

    IF DATABASE_PRINCIPAL_ID(@proxy_account) IS NULL
    BEGIN
        SELECT
            @sql =
                N''CREATE USER '' +
                QUOTENAME(@proxy_account) +
                N'' FOR LOGIN '' +
                QUOTENAME(@proxy_account) +
                N'';'';

        EXECUTE sys.sp_executesql
            @sql;
    END;

    IF IS_ROLEMEMBER(N''run_ledger_reader'', @proxy_account) = 0
    BEGIN
        SELECT
            @sql =
                N''ALTER ROLE run_ledger_reader ADD MEMBER '' +
                QUOTENAME(@proxy_account) +
                N'';'';

        EXECUTE sys.sp_executesql
            @sql;
    END;
END;';

BEGIN TRY
    /* Start clean: remove what an earlier run of this test left */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    /* The login that plants things. It holds only SQLAgentUserRole in msdb, the role that the threat is about. */
    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
        @sql = N'CREATE LOGIN ' + QUOTENAME(@planter) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL,
        @planter_sid = SUSER_SID(@planter);

    SELECT
        @sql = N'CREATE USER ' + QUOTENAME(@planter) + N' FOR LOGIN ' + QUOTENAME(@planter) + N'; ALTER ROLE SQLAgentUserRole ADD MEMBER ' + QUOTENAME(@planter) + N';';

    EXECUTE msdb.sys.sp_executesql
        @sql;

    /*
    Case 1: the planter makes the job, with its own step, and the job batch runs after it.
    */
    EXECUTE msdb.sys.sp_executesql
        N'
        EXECUTE AS LOGIN = @planter;

        BEGIN TRY
            EXECUTE dbo.sp_add_job
                @job_name = @job_name,
                @enabled = 1,
                @description = N''planted job'';

            EXECUTE dbo.sp_add_jobstep
                @job_name = @job_name,
                @step_id = 1,
                @step_name = N''planted'',
                @subsystem = N''TSQL'',
                @command = N''SELECT 1;'';

            REVERT;
        END TRY
        BEGIN CATCH
            REVERT;

            THROW;
        END CATCH;
        ',
        N'@job_name sysname, @planter sysname',
        @job_name = @job_name,
        @planter = @planter;

    SELECT
        @job_id = j.job_id,
        @version_before = j.version_number,
        @modified_before = j.date_modified
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = @job_name;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @job_batch;

        SELECT
            @error_number = NULL,
            @error_message = NULL;
    END TRY
    BEGIN CATCH
        SELECT
            @error_number = ERROR_NUMBER(),
            @error_message = ERROR_MESSAGE();
    END CATCH;

    IF @error_number IS NULL
    OR @error_number <> 50118
    BEGIN
        SELECT
            @error_message =
                N'Case 1 (a job of the name, owned by another login): the error was ' +
                ISNULL(CONVERT(nvarchar(20), @error_number), N'none') +
                N' (expected 50118).';

        THROW 51210, @error_message, 1;
    END;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysjobs AS j
    WHERE j.job_id = @job_id
    AND   j.owner_sid = @planter_sid
    AND   j.description = N'planted job'
    AND   j.version_number = @version_before
    AND   j.date_modified = @modified_before;

    IF @found <> 1
    BEGIN
        THROW 51211, N'Case 1: the planted job was changed (owner, description, version number or modified date).', 1;
    END;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysjobsteps AS js
    WHERE js.job_id = @job_id
    AND   js.step_id = 1
    AND   js.step_name = N'planted'
    AND   js.command = N'SELECT 1;';

    IF @found <> 1
    OR EXISTS
       (
           SELECT
               1/0
           FROM msdb.dbo.sysjobsteps AS js
           WHERE js.job_id = @job_id
           AND   js.step_id <> 1
       )
    BEGIN
        THROW 51212, N'Case 1: the steps of the planted job were changed.', 1;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobschedules AS jsc
        WHERE jsc.job_id = @job_id
    )
    OR EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysschedules AS s
        WHERE s.name = @schedule_name
    )
    BEGIN
        THROW 51213, N'Case 1: a schedule was made or attached to the planted job.', 1;
    END;

    SELECT
        @cases += 1;

    /*
    Case 2: the planter makes the schedule, no job exists, and the job batch runs after it. The batch
    makes its own job, and then must not attach the schedule that it did not make.
    */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
        @sql = N'CREATE LOGIN ' + QUOTENAME(@planter) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL,
        @planter_sid = SUSER_SID(@planter);

    SELECT
        @sql = N'CREATE USER ' + QUOTENAME(@planter) + N' FOR LOGIN ' + QUOTENAME(@planter) + N'; ALTER ROLE SQLAgentUserRole ADD MEMBER ' + QUOTENAME(@planter) + N';';

    EXECUTE msdb.sys.sp_executesql
        @sql;

    EXECUTE msdb.sys.sp_executesql
        N'
        EXECUTE AS LOGIN = @planter;

        BEGIN TRY
            EXECUTE dbo.sp_add_schedule
                @schedule_name = @schedule_name,
                @enabled = 1,
                @freq_type = 4,
                @freq_interval = 1;

            REVERT;
        END TRY
        BEGIN CATCH
            REVERT;

            THROW;
        END CATCH;
        ',
        N'@schedule_name sysname, @planter sysname',
        @schedule_name = @schedule_name,
        @planter = @planter;

    SELECT
        @schedule_id = s.schedule_id
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = @schedule_name;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @job_batch;

        SELECT
            @error_number = NULL,
            @error_message = NULL;
    END TRY
    BEGIN CATCH
        SELECT
            @error_number = ERROR_NUMBER(),
            @error_message = ERROR_MESSAGE();
    END CATCH;

    IF @error_number IS NULL
    OR @error_number <> 50119
    BEGIN
        SELECT
            @error_message =
                N'Case 2 (a schedule of the name that the job does not hold): the error was ' +
                ISNULL(CONVERT(nvarchar(20), @error_number), N'none') +
                N' (expected 50119).';

        THROW 51220, @error_message, 1;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobschedules AS jsc
        WHERE jsc.schedule_id = @schedule_id
    )
    BEGIN
        THROW 51221, N'Case 2: the planted schedule was attached to a job.', 1;
    END;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysschedules AS s
    WHERE s.schedule_id = @schedule_id
    AND   s.name = @schedule_name
    AND   s.owner_sid = @planter_sid;

    IF @found <> 1
    BEGIN
        THROW 51222, N'Case 2: the planted schedule was changed or dropped.', 1;
    END;

    SELECT
        @cases += 1;

    /*
    Case 3: a plain install, then a rerun. Both pass, the job ends up owned by sa with one step and
    the schedule attached, and the rerun changes nothing.
    */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    EXECUTE sys.sp_executesql
        @job_batch;

    SELECT
        @job_id = j.job_id,
        @version_before = j.version_number,
        @modified_before = j.date_modified
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = @job_name;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysjobs AS j
    JOIN msdb.dbo.sysjobsteps AS js
      ON js.job_id = j.job_id
    JOIN msdb.dbo.sysjobschedules AS jsc
      ON jsc.job_id = j.job_id
    JOIN msdb.dbo.sysschedules AS s
      ON s.schedule_id = jsc.schedule_id
    WHERE j.job_id = @job_id
    AND   j.owner_sid = 0x01
    AND   js.step_id = 1
    AND   s.name = @schedule_name;

    IF @found <> 1
    BEGIN
        THROW 51230, N'Case 3: a plain install did not make a job owned by sa with one step and its schedule attached.', 1;
    END;

    EXECUTE sys.sp_executesql
        @job_batch;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysjobs AS j
    WHERE j.job_id = @job_id
    AND   j.version_number = @version_before
    AND   j.date_modified = @modified_before;

    IF @found <> 1
    OR
    (
        SELECT
            COUNT_BIG(*)
        FROM msdb.dbo.sysschedules AS s
        WHERE s.name = @schedule_name
    ) <> 1
    BEGIN
        THROW 51231, N'Case 3: a rerun changed the job or made a second schedule.', 1;
    END;

    SELECT
        @cases += 1;

    /*
    Case 4: a proxy account with no domain that is the name of a SQL login. The batch must stop
    with 50120 and go no further.
    */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
        @sql = N'CREATE LOGIN ' + QUOTENAME(@sqlproxy) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @login_batch;

        SELECT
            @error_number = NULL,
            @error_message = NULL;
    END TRY
    BEGIN CATCH
        SELECT
            @error_number = ERROR_NUMBER(),
            @error_message = ERROR_MESSAGE();
    END CATCH;

    IF @error_number IS NULL
    OR @error_number <> 50120
    BEGIN
        SELECT
            @error_message =
                N'Case 4 (a proxy account that is a SQL login): the error was ' +
                ISNULL(CONVERT(nvarchar(20), @error_number), N'none') +
                N' (expected 50120).' +
                ISNULL(N' The message: ' + @error_message, N'');

        THROW 51250, @error_message, 1;
    END;

    IF DATABASE_PRINCIPAL_ID(@sqlproxy) IS NOT NULL
    OR SUSER_ID(@sqlproxy) IS NULL
    BEGIN
        THROW 51251, N'Case 4: the stop came after a database user was made for the SQL login, or the login is gone.', 1;
    END;

    SELECT
        @cases += 1;

    /*
    Case 5: the job is replaced while the job batch runs. The planter makes job 1, and the batch reads
    it. Then the planter drops job 1 and, after the test of the job, makes job 2 of the same name with
    a second step of its own. The run goes through a copy of the batch with these two calls put in at
    two places of its text, before the test of the job and before the update of the job. A batch that
    tests and updates the job by its name finds nothing wrong at the test and gives job 2 to sa. A
    batch that works on the id that it read stops at the test, with 50118, because that job is gone.
    */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
        @sql = N'CREATE LOGIN ' + QUOTENAME(@planter) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL,
        @planter_sid = SUSER_SID(@planter);

    SELECT
        @sql = N'CREATE USER ' + QUOTENAME(@planter) + N' FOR LOGIN ' + QUOTENAME(@planter) + N'; ALTER ROLE SQLAgentUserRole ADD MEMBER ' + QUOTENAME(@planter) + N';';

    EXECUTE msdb.sys.sp_executesql
        @sql;

    EXECUTE msdb.sys.sp_executesql
        N'
        EXECUTE AS LOGIN = @planter;

        BEGIN TRY
            EXECUTE dbo.sp_add_job
                @job_name = @job_name,
                @enabled = 1,
                @description = N''planted job 1'';

            EXECUTE dbo.sp_add_jobstep
                @job_name = @job_name,
                @step_id = 1,
                @step_name = N''planted'',
                @subsystem = N''TSQL'',
                @command = N''SELECT 1;'';

            REVERT;
        END TRY
        BEGIN CATCH
            REVERT;

            THROW;
        END CATCH;
        ',
        N'@job_name sysname, @planter sysname',
        @job_name = @job_name,
        @planter = @planter;

    SELECT
        @nl =
            CASE
                WHEN CHARINDEX(NCHAR(13), @job_batch) > 0
                THEN CONVERT(nvarchar(2), NCHAR(13) + NCHAR(10))
                ELSE CONVERT(nvarchar(2), NCHAR(10))
            END;

    /*
    The two places are the comments of the batch in front of the test of the job and in front of
    its update. The text of the place has to be in the batch once.
    */
    SELECT
        @anchor_a = N'        /*' + @nl + N'        The stops at the top of the script',
        @anchor_b = N'        /*' + @nl + N'        An update raises the version number',
        @plant_drop = N'
        EXECUTE AS LOGIN = @planter;

        BEGIN TRY
            EXECUTE dbo.sp_delete_job
                @job_name = @job_name;

            REVERT;
        END TRY
        BEGIN CATCH
            REVERT;

            THROW;
        END CATCH;
        ',
        @plant_make = N'
        EXECUTE AS LOGIN = @planter;

        BEGIN TRY
            EXECUTE dbo.sp_add_job
                @job_name = @job_name,
                @enabled = 1,
                @description = N''planted job 2'';

            EXECUTE dbo.sp_add_jobstep
                @job_name = @job_name,
                @step_id = 1,
                @step_name = N''planted'',
                @subsystem = N''TSQL'',
                @command = N''SELECT 1;'';

            EXECUTE dbo.sp_add_jobstep
                @job_name = @job_name,
                @step_id = 2,
                @step_name = N''planted 2'',
                @subsystem = N''TSQL'',
                @command = N''SELECT 2;'';

            REVERT;
        END TRY
        BEGIN CATCH
            REVERT;

            THROW;
        END CATCH;
        ';

    IF (LEN(REPLACE(@job_batch, @anchor_a, N'')) + 0) <> LEN(@job_batch) - LEN(@anchor_a)
    OR (LEN(REPLACE(@job_batch, @anchor_b, N'')) + 0) <> LEN(@job_batch) - LEN(@anchor_b)
    BEGIN
        THROW 51260, N'Case 5: the job batch does not hold the test of the job and its update at the places where the planter works, each once.', 1;
    END;

    SELECT
        @raced_batch =
            REPLACE
            (
                REPLACE
                (
                    @job_batch,
                    @anchor_a,
                    N'        EXECUTE msdb.sys.sp_executesql N''' + REPLACE(@plant_drop, N'''', N'''''') +
                    N''', N''@job_name sysname, @planter sysname'', @job_name = @job_name, @planter = N''' + @planter + N''';' +
                    @nl + @anchor_a
                ),
                @anchor_b,
                N'        EXECUTE msdb.sys.sp_executesql N''' + REPLACE(@plant_make, N'''', N'''''') +
                N''', N''@job_name sysname, @planter sysname'', @job_name = @job_name, @planter = N''' + @planter + N''';' +
                @nl + @anchor_b
            );

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @raced_batch;

        SELECT
            @error_number = NULL,
            @error_message = NULL;
    END TRY
    BEGIN CATCH
        SELECT
            @error_number = ERROR_NUMBER(),
            @error_message = ERROR_MESSAGE();
    END CATCH;

    IF @error_number IS NULL
    OR @error_number <> 50118
    BEGIN
        SELECT
            @error_message =
                N'Case 5 (a job replaced while the batch runs): the error was ' +
                ISNULL(CONVERT(nvarchar(20), @error_number), N'none') +
                N' (expected 50118).' +
                ISNULL(N' The message: ' + @error_message, N'');

        THROW 51261, @error_message, 1;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobs AS j
        WHERE j.name = @job_name
        AND   j.owner_sid <> @planter_sid
    )
    OR EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysjobs AS j
        JOIN msdb.dbo.sysjobschedules AS jsc
          ON jsc.job_id = j.job_id
        WHERE j.name = @job_name
    )
    OR EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysschedules AS s
        WHERE s.name = @schedule_name
    )
    BEGIN
        THROW 51262, N'Case 5: the job that replaced the planted one was given to another owner, or a schedule was made or attached.', 1;
    END;

    SELECT
        @cases += 1;

    /*
    Case 6: a schedule of the name is attached to the job already, and its owner is not a member of
    sysadmin. An older version of the script attached such a schedule, so a rerun finds it. The batch
    must stop with 50119 and change nothing: the job keeps its version number, and the schedule keeps
    its owner and stays attached. A plain install first, so that the job and the schedule are the ones
    that the script makes, then the owner of the schedule is changed to the planter, and the rerun.
    */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    SELECT
        @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
        @sql = N'CREATE LOGIN ' + QUOTENAME(@planter) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

    EXECUTE sys.sp_executesql
        @sql;

    SELECT
        @password = NULL,
        @planter_sid = SUSER_SID(@planter);

    EXECUTE sys.sp_executesql
        @job_batch;

    SELECT
        @job_id = j.job_id
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = @job_name;

    SELECT
        @schedule_id = s.schedule_id
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = @schedule_name;

    EXECUTE msdb.dbo.sp_update_schedule
        @schedule_id = @schedule_id,
        @owner_login_name = @planter;

    SELECT
        @version_before = j.version_number,
        @modified_before = j.date_modified
    FROM msdb.dbo.sysjobs AS j
    WHERE j.job_id = @job_id;

    IF NOT EXISTS
    (
        SELECT
            1/0
        FROM msdb.dbo.sysschedules AS s
        WHERE s.schedule_id = @schedule_id
        AND   s.owner_sid = @planter_sid
    )
    BEGIN
        THROW 51270, N'Case 6: the test could not hand the schedule to the planter.', 1;
    END;

    BEGIN TRY
        EXECUTE sys.sp_executesql
            @job_batch;

        SELECT
            @error_number = NULL,
            @error_message = NULL;
    END TRY
    BEGIN CATCH
        SELECT
            @error_number = ERROR_NUMBER(),
            @error_message = ERROR_MESSAGE();
    END CATCH;

    IF @error_number IS NULL
    OR @error_number <> 50119
    BEGIN
        SELECT
            @error_message =
                N'Case 6 (a schedule of the name owned by a login outside sysadmin): the error was ' +
                ISNULL(CONVERT(nvarchar(20), @error_number), N'none') +
                N' (expected 50119).';

        THROW 51271, @error_message, 1;
    END;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysjobs AS j
    WHERE j.job_id = @job_id
    AND   j.version_number = @version_before
    AND   j.date_modified = @modified_before;

    IF @found <> 1
    BEGIN
        THROW 51272, N'Case 6: the job was changed (version number or modified date).', 1;
    END;

    SELECT
        @found = COUNT_BIG(*)
    FROM msdb.dbo.sysschedules AS s
    JOIN msdb.dbo.sysjobschedules AS jsc
      ON jsc.schedule_id = s.schedule_id
    WHERE s.schedule_id = @schedule_id
    AND   s.owner_sid = @planter_sid
    AND   jsc.job_id = @job_id;

    IF @found <> 1
    OR
    (
        SELECT
            COUNT_BIG(*)
        FROM msdb.dbo.sysschedules AS s
        WHERE s.name = @schedule_name
    ) <> 1
    BEGIN
        THROW 51273, N'Case 6: the schedule changed owner, was detached, or a second schedule was made.', 1;
    END;

    SELECT
        @cases += 1;
END TRY
BEGIN CATCH
    /* Drop what this run made, then raise the error that was caught */
    SELECT
        @error_message = ERROR_MESSAGE(),
        @error_number = ERROR_NUMBER();

    WHILE SUSER_SNAME() <> ORIGINAL_LOGIN()
    BEGIN
        REVERT;
    END;

    EXECUTE sys.sp_executesql
        @cleanup,
        N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
        @job_name = @job_name,
        @schedule_name = @schedule_name,
        @planter = @planter,
        @sqlproxy = @sqlproxy;

    THROW;
END CATCH;

/* Drop everything this test made */
EXECUTE sys.sp_executesql
    @cleanup,
    N'@job_name sysname, @schedule_name sysname, @planter sysname, @sqlproxy sysname',
    @job_name = @job_name,
    @schedule_name = @schedule_name,
    @planter = @planter,
    @sqlproxy = @sqlproxy;

IF EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysjobs AS j
    WHERE j.name = @job_name
)
OR EXISTS
(
    SELECT
        1/0
    FROM msdb.dbo.sysschedules AS s
    WHERE s.name = @schedule_name
)
OR SUSER_ID(@planter) IS NOT NULL
OR SUSER_ID(@sqlproxy) IS NOT NULL
OR DATABASE_PRINCIPAL_ID(@sqlproxy) IS NOT NULL
BEGIN
    THROW 51240, N'The test left a job, a schedule, a login or a database user behind.', 1;
END;

PRINT CONCAT(N'cases run: ', @cases);
PRINT N'ALL CASES PASSED';
