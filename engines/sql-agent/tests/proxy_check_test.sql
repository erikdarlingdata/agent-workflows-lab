/*
Live test for the proxy rights check in install_missed_run_alarm.sql (#54). Run it on a
test instance, never on a production server, as a member of sysadmin, in master. In any
other database its GRANT statements fail with error 4621, so its first case reports error
4621 where it expects 51020, and the file stops there (server permissions are granted only
in master):

    sqlcmd -S <server> -d master -E -b -i engines/sql-agent/tests/proxy_check_test.sql

It makes throwaway logins and one throwaway user-defined server role, all named with the
prefix awl_pcheck_. It runs the check batch of the install script against each login, and
checks the answers and the decision: a plain login passes, and a login with IMPERSONATE on
sa, with CONTROL on sa, with ALTER on another login, with ALTER, CONTROL or TAKE OWNERSHIP
on a server role that holds CONTROL SERVER, or with VIEW SERVER STATE stops, and so does a
right on a login or a server role that has a dot in its name, and so does a right on a login made from a certificate (a login
type other than S, U and G). Then it drops everything it
made, also when a check fails.
It touches nothing else: sa only gets a grant to a throwaway login, and the grant goes when
the login is dropped.

The first pass is one more case: it forces an error between EXECUTE AS and REVERT, which
leaves the session running as the test login, and checks that the test reverts and still
drops every principal it made (#68). The last pass breaks the check batch itself after its
EXECUTE AS, and checks that the batch reverts in its own scope, so the error arrives with
the session as the original login. The script sets QUOTED_IDENTIFIER
and ANSI_NULLS ON itself, because sqlcmd 18 starts with them OFF and the check batch needs them ON.

SQL generates each password and nothing prints it. The logins are made with CHECK_POLICY = OFF.

It is one batch, so it stops at the first wrong result, and the failure message names the
case and the answers it got. With sqlcmd -b the exit code is not 0. The last line it prints is
ALL CASES PASSED. If that line is missing, the test failed.

The batch text and the decision below are a copy of the install script, so that this test
runs without installing anything. InstallScriptTests in test_run_alarm.py compares the copy
with the install script, so a change to one without the other fails there.

A plain login is expected to hold no server right beyond what public holds. An instance where
public holds more than the defaults (for example VIEW SERVER STATE) fails the plain case.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET NOCOUNT, XACT_ABORT ON;

IF IS_SRVROLEMEMBER(N'sysadmin') IS NULL
OR IS_SRVROLEMEMBER(N'sysadmin') <> 1
BEGIN
    THROW 51002, N'proxy_check_test.sql must run as a member of sysadmin, on a test instance.', 1;
END;

DECLARE
    @prefix nvarchar(20) = N'awl_pcheck_',
    @cleanup nvarchar(max) = N'
        DECLARE
            @name sysname,
            @sql nvarchar(max);

        SELECT
            @name = MIN(p.name)
        FROM sys.server_principals AS p
        WHERE p.type IN (N''S'', N''C'')
        AND   LEFT(p.name, LEN(@prefix)) = @prefix;

        WHILE @name IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP LOGIN '' + QUOTENAME(@name) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;

            SELECT
                @name = MIN(p.name)
            FROM sys.server_principals AS p
            WHERE p.type IN (N''S'', N''C'')
            AND   LEFT(p.name, LEN(@prefix)) = @prefix;
        END;

        SELECT
            @name = MIN(c.name)
        FROM sys.certificates AS c
        WHERE LEFT(c.name, LEN(@prefix)) = @prefix;

        WHILE @name IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP CERTIFICATE '' + QUOTENAME(@name) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;

            SELECT
                @name = MIN(c.name)
            FROM sys.certificates AS c
            WHERE LEFT(c.name, LEN(@prefix)) = @prefix;
        END;

        SELECT
            @name = MIN(p.name)
        FROM sys.server_principals AS p
        WHERE p.type = N''R''
        AND   p.is_fixed_role = 0
        AND   LEFT(p.name, LEN(@prefix)) = @prefix;

        WHILE @name IS NOT NULL
        BEGIN
            SELECT
                @sql = N''DROP SERVER ROLE '' + QUOTENAME(@name) + N'';'';

            EXECUTE sys.sp_executesql
                @sql;

            SELECT
                @name = MIN(p.name)
            FROM sys.server_principals AS p
            WHERE p.type = N''R''
            AND   p.is_fixed_role = 0
            AND   LEFT(p.name, LEN(@prefix)) = @prefix;
        END;
        ',
    @check_sql nvarchar(max) =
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
            ',
    @sql nvarchar(max) = N'',
    @failure nvarchar(2048) = NULL,
    @leftover bigint = NULL,
    @case_id integer = 1,
    @phase integer = 1,
    @error_number integer = NULL,
    @case_count integer = 0,
    @session_login sysname = NULL,
    @login sysname = NULL,
    @case_name sysname = NULL,
    @password nvarchar(200) = NULL,
    @stops_expected bit = NULL,
    @stops_found bit = NULL,
    @problem nvarchar(2048) = NULL,
    @expected_roles bigint = NULL,
    @expected_control integer = NULL,
    @rights_min bigint = NULL,
    @rights_max bigint = NULL,
    @expected_impersonable bigint = NULL,
    @expected_alterable bigint = NULL,
    @names_like nvarchar(200) = NULL,
    @is_sysadmin integer = NULL,
    @has_control integer = NULL,
    @other_roles bigint = NULL,
    @other_rights bigint = NULL,
    @right_names nvarchar(max) = NULL,
    @impersonable bigint = NULL,
    @alterable_roles bigint = NULL;

DECLARE
    @cases TABLE
(
    case_id integer NOT NULL PRIMARY KEY,
    case_name sysname NOT NULL,
    login sysname NOT NULL,
    stops bit NOT NULL,
    other_roles bigint NOT NULL,
    has_control integer NOT NULL,
    rights_min bigint NOT NULL,
    rights_max bigint NOT NULL,
    impersonable bigint NOT NULL,
    alterable_roles bigint NOT NULL,
    names_like nvarchar(200) NULL
);

/* The answers each login must give. A NULL name pattern means the names must be NULL */
INSERT
    @cases
(
    case_id,
    case_name,
    login,
    stops,
    other_roles,
    has_control,
    rights_min,
    rights_max,
    impersonable,
    alterable_roles,
    names_like
)
VALUES
    (1, N'plain login passes', @prefix + N'plain', 0, 0, 0, 0, 0, 0, 0, NULL),
    (2, N'IMPERSONATE on sa stops', @prefix + N'imp_sa', 1, 0, 0, 0, 0, 1, 0, NULL),
    (3, N'CONTROL on sa stops', @prefix + N'ctl_sa', 1, 0, 0, 0, 0, 1, 0, NULL),
    (4, N'ALTER on a role that holds CONTROL SERVER stops', @prefix + N'role_alter', 1, 0, 0, 0, 0, 0, 1, NULL),
    (5, N'CONTROL on a role that holds CONTROL SERVER stops', @prefix + N'role_control', 1, 0, 0, 0, 0, 0, 1, NULL),
    (6, N'VIEW SERVER STATE stops and the right is named', @prefix + N'view_state', 1, 0, 0, 1, 100, 0, 0, N'%VIEW SERVER STATE%'),
    (7, N'TAKE OWNERSHIP on a role that holds CONTROL SERVER stops', @prefix + N'role_owner', 1, 0, 0, 0, 0, 0, 1, NULL),
    (8, N'IMPERSONATE on a login with a dot in its name stops', @prefix + N'imp_dot', 1, 0, 0, 0, 0, 1, 0, NULL),
    (9, N'ALTER on a role with a dot in its name stops', @prefix + N'role_dot_alter', 1, 0, 0, 0, 0, 0, 1, NULL),
    (10, N'ALTER on another login stops', @prefix + N'login_alter', 1, 0, 0, 0, 0, 1, 0, NULL),
    (11, N'ALTER on a login made from a certificate stops', @prefix + N'imp_cert', 1, 0, 0, 0, 0, 1, 0, NULL);

SELECT
    @case_count = COUNT_BIG(*)
FROM @cases AS c;

/* Three passes. Pass 1 forces an error between EXECUTE AS and REVERT and checks that the cleanup still drops everything.
   Pass 2 runs the cases. Pass 3 breaks the check batch after its EXECUTE AS and checks that the batch reverted itself, so the
   error arrives here with the session as the original login. Each pass makes its principals and drops them. */
WHILE @phase <= 3
BEGIN
    /* Start clean: remove what an earlier run of this test left */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@prefix nvarchar(20)',
        @prefix = @prefix;

    BEGIN TRY
        /* One login for each case, with a password that only this batch knows */
        SELECT
            @case_id = MIN(c.case_id)
        FROM @cases AS c;

        WHILE @case_id IS NOT NULL
        BEGIN
            SELECT
                @login = c.login
            FROM @cases AS c
            WHERE c.case_id = @case_id;

            SELECT
                @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
                @sql = N'CREATE LOGIN ' + QUOTENAME(@login) + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

            EXECUTE sys.sp_executesql
                @sql;

            SELECT
                @case_id = MIN(c.case_id)
            FROM @cases AS c
            WHERE c.case_id > @case_id;
        END;

        SELECT
            @password = NULL,
            @sql = N'CREATE SERVER ROLE ' + QUOTENAME(@prefix + N'role') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT CONTROL SERVER TO ' + QUOTENAME(@prefix + N'role') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT IMPERSONATE ON LOGIN::sa TO ' + QUOTENAME(@prefix + N'imp_sa') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT CONTROL ON LOGIN::sa TO ' + QUOTENAME(@prefix + N'ctl_sa') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT ALTER ON SERVER ROLE::' + QUOTENAME(@prefix + N'role') + N' TO ' + QUOTENAME(@prefix + N'role_alter') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT CONTROL ON SERVER ROLE::' + QUOTENAME(@prefix + N'role') + N' TO ' + QUOTENAME(@prefix + N'role_control') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT TAKE OWNERSHIP ON SERVER ROLE::' + QUOTENAME(@prefix + N'role') + N' TO ' + QUOTENAME(@prefix + N'role_owner') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT VIEW SERVER STATE TO ' + QUOTENAME(@prefix + N'view_state') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        /* A login and a role with a dot in the name, and a right on each. The check batch passes the names to
           HAS_PERMS_BY_NAME, which reads a dot as the separator of a multi-part name, so a name that is not quoted
           answers 0 for a right the account holds. */
        SELECT
            @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
            @sql = N'CREATE LOGIN ' + QUOTENAME(@prefix + N'target.dot') + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @password = NULL,
            @sql = N'CREATE SERVER ROLE ' + QUOTENAME(@prefix + N'role.dot') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT IMPERSONATE ON LOGIN::' + QUOTENAME(@prefix + N'target.dot') + N' TO ' + QUOTENAME(@prefix + N'imp_dot') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT ALTER ON SERVER ROLE::' + QUOTENAME(@prefix + N'role.dot') + N' TO ' + QUOTENAME(@prefix + N'role_dot_alter') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        /* ALTER on a login lets the account reset the password of that login, so it counts like IMPERSONATE. The target is a login
           with a plain name, and a second one is the account that holds the right. */
        SELECT
            @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
            @sql = N'CREATE LOGIN ' + QUOTENAME(@prefix + N'target') + N' WITH PASSWORD = N''' + @password + N''', CHECK_POLICY = OFF;';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @password = NULL,
            @sql = N'GRANT ALTER ON LOGIN::' + QUOTENAME(@prefix + N'target') + N' TO ' + QUOTENAME(@prefix + N'login_alter') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        /* A right on a login that is not a Windows or SQL login. The login made from a certificate has type C, and the count of logins
           the account can impersonate or alter must read every login type except a server role, not only S, U and G. The engine does
           not allow IMPERSONATE on a login of this type, so the right is ALTER, which the count reads too. */
        SELECT
            @password = CONVERT(nvarchar(36), NEWID()) + N'-' + CONVERT(nvarchar(36), NEWID()),
            @sql = N'CREATE CERTIFICATE ' + QUOTENAME(@prefix + N'cert') + N' ENCRYPTION BY PASSWORD = N''' + @password + N''' WITH SUBJECT = N''awl_pcheck_cert'';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @password = NULL;

        SELECT
            @sql = N'CREATE LOGIN ' + QUOTENAME(@prefix + N'target_cert') + N' FROM CERTIFICATE ' + QUOTENAME(@prefix + N'cert') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        SELECT
            @sql = N'GRANT ALTER ON LOGIN::' + QUOTENAME(@prefix + N'target_cert') + N' TO ' + QUOTENAME(@prefix + N'imp_cert') + N';';

        EXECUTE sys.sp_executesql
            @sql;

        IF @phase = 1
        BEGIN
            /* The forced case: an error between EXECUTE AS and REVERT leaves the session running as the test login. The CATCH below must
               REVERT, or the cleanup runs as that login, sees only itself and fails with error 15151, and every login stays (#68). */
            SELECT
                @login = @prefix + N'plain';

            EXECUTE master.sys.sp_executesql
                N'EXECUTE AS LOGIN = @account; THROW 51020, N''forced error while impersonating'', 1;',
                N'@account sysname',
                @account = @login;
        END
        ELSE IF @phase = 3
        BEGIN
            /* An error inside the check batch, after EXECUTE AS: the batch must revert in its own scope, so the session is the original
               login when the error arrives here. The CATCH below records the login before it reverts anything. The check batch is
               changed to a text that fails with error 245 (a conversion that cannot work). */
            SELECT
                @login = @prefix + N'plain',
                @sql =
                    REPLACE
                    (
                        @check_sql,
                        N'WHERE mp.permission_name <> N''CONNECT SQL''',
                        N'WHERE mp.permission_name <> CONVERT(integer, N''x'')'
                    );

            IF @sql = @check_sql
            BEGIN
                THROW 51096, N'The check batch has no text that this case can break.', 1;
            END;

            EXECUTE master.sys.sp_executesql
                @sql,
                N'@account sysname, @is_sysadmin integer OUTPUT, @has_control integer OUTPUT, @other_roles bigint OUTPUT, @other_rights bigint OUTPUT, @right_names nvarchar(max) OUTPUT, @impersonable bigint OUTPUT, @alterable_roles bigint OUTPUT',
                @account = @login,
                @is_sysadmin = @is_sysadmin OUTPUT,
                @has_control = @has_control OUTPUT,
                @other_roles = @other_roles OUTPUT,
                @other_rights = @other_rights OUTPUT,
                @right_names = @right_names OUTPUT,
                @impersonable = @impersonable OUTPUT,
                @alterable_roles = @alterable_roles OUTPUT;
        END
        ELSE
        BEGIN
            /* Each case runs the check batch of the install script, as the install script runs it */
            SELECT
                @case_id = MIN(c.case_id)
            FROM @cases AS c;

            WHILE @case_id IS NOT NULL
            BEGIN
                SELECT
                    @case_name = c.case_name,
                    @login = c.login,
                    @stops_expected = c.stops,
                    @expected_roles = c.other_roles,
                    @expected_control = c.has_control,
                    @rights_min = c.rights_min,
                    @rights_max = c.rights_max,
                    @expected_impersonable = c.impersonable,
                    @expected_alterable = c.alterable_roles,
                    @names_like = c.names_like
                FROM @cases AS c
                WHERE c.case_id = @case_id;

                SELECT
                    @is_sysadmin = NULL,
                    @has_control = NULL,
                    @other_roles = NULL,
                    @other_rights = NULL,
                    @right_names = NULL,
                    @impersonable = NULL,
                    @alterable_roles = NULL;

                EXECUTE master.sys.sp_executesql
                    @check_sql,
                    N'@account sysname, @is_sysadmin integer OUTPUT, @has_control integer OUTPUT, @other_roles bigint OUTPUT, @other_rights bigint OUTPUT, @right_names nvarchar(max) OUTPUT, @impersonable bigint OUTPUT, @alterable_roles bigint OUTPUT',
                    @account = @login,
                    @is_sysadmin = @is_sysadmin OUTPUT,
                    @has_control = @has_control OUTPUT,
                    @other_roles = @other_roles OUTPUT,
                    @other_rights = @other_rights OUTPUT,
                    @right_names = @right_names OUTPUT,
                    @impersonable = @impersonable OUTPUT,
                    @alterable_roles = @alterable_roles OUTPUT;

                /* The decision of the install script. A NULL answer is a problem below, never a pass */
                SELECT
                    @stops_found =
                        CASE
                            WHEN @other_roles > 0
                            OR   @has_control = 1
                            OR   @other_rights > 0
                            OR   @impersonable > 0
                            OR   @alterable_roles > 0
                            THEN 1
                            ELSE 0
                        END;

                SELECT
                    @problem =
                        CASE WHEN @is_sysadmin = 0 THEN N'' ELSE N' is_sysadmin=' + ISNULL(CONVERT(nvarchar(20), @is_sysadmin), N'NULL') END +
                        CASE WHEN @has_control = @expected_control THEN N'' ELSE N' has_control=' + ISNULL(CONVERT(nvarchar(20), @has_control), N'NULL') END +
                        CASE WHEN @other_roles = @expected_roles THEN N'' ELSE N' other_roles=' + ISNULL(CONVERT(nvarchar(20), @other_roles), N'NULL') END +
                        CASE WHEN @other_rights BETWEEN @rights_min AND @rights_max THEN N'' ELSE N' other_rights=' + ISNULL(CONVERT(nvarchar(20), @other_rights), N'NULL') END +
                        CASE WHEN @impersonable = @expected_impersonable THEN N'' ELSE N' impersonable=' + ISNULL(CONVERT(nvarchar(20), @impersonable), N'NULL') END +
                        CASE WHEN @alterable_roles = @expected_alterable THEN N'' ELSE N' alterable_roles=' + ISNULL(CONVERT(nvarchar(20), @alterable_roles), N'NULL') END +
                        CASE
                            WHEN @names_like IS NULL AND @right_names IS NULL THEN N''
                            WHEN @right_names LIKE @names_like THEN N''
                            ELSE N' right_names=' + ISNULL(@right_names, N'NULL')
                        END +
                        CASE WHEN @stops_found = @stops_expected THEN N'' ELSE N' stops=' + ISNULL(CONVERT(nvarchar(20), @stops_found), N'NULL') END;

                IF @problem <> N''
                BEGIN
                    SELECT
                        @problem = N'Case ' + @case_name + N' got a wrong answer:' + @problem;

                    THROW 51010, @problem, 1;
                END;

                PRINT N'passed: ' + @case_name;

                SELECT
                    @case_id = MIN(c.case_id)
                FROM @cases AS c
                WHERE c.case_id > @case_id;
            END;
        END;

    END TRY
    BEGIN CATCH
        SELECT
            @failure = ERROR_MESSAGE(),
            @error_number = ERROR_NUMBER(),
            @session_login = SUSER_SNAME();

        /* An error between EXECUTE AS and REVERT leaves the session as the test login. Revert before the cleanup, which must run as the
           login that started the session (#68) */
        WHILE SUSER_SNAME() <> ORIGINAL_LOGIN()
        BEGIN
            REVERT;
        END;
    END CATCH;

    /* Drop everything this test made, whether or not a case failed */
    EXECUTE sys.sp_executesql
        @cleanup,
        N'@prefix nvarchar(20)',
        @prefix = @prefix;

    SELECT
        @leftover =
        (
            SELECT
                COUNT_BIG(*)
            FROM sys.server_principals AS p
            WHERE LEFT(p.name, LEN(@prefix)) = @prefix
        ) +
        (
            SELECT
                COUNT_BIG(*)
            FROM master.sys.database_principals AS dp
            WHERE LEFT(dp.name, LEN(@prefix)) = @prefix
        );

    IF @phase = 1
    BEGIN
        /* The forced case must have been caught, with the session as sa again, and the cleanup must have left nothing */
        IF @failure IS NULL
        OR @error_number IS NULL
        OR @error_number <> 51020
        OR @leftover IS NULL
        OR @leftover <> 0
        OR SUSER_SNAME() <> ORIGINAL_LOGIN()
        BEGIN
            SELECT
                @problem =
                    N'Case an error between EXECUTE AS and REVERT: the error was ' + ISNULL(CONVERT(nvarchar(20), @error_number), N'NULL') +
                    N' (expected 51020), principals left ' + ISNULL(CONVERT(nvarchar(20), @leftover), N'NULL') +
                    N' (expected 0), session login ' + ISNULL(SUSER_SNAME(), N'NULL') + N' (expected ' + ISNULL(ORIGINAL_LOGIN(), N'NULL') + N').';

            THROW 51097, @problem, 1;
        END;

        PRINT N'passed: an error between EXECUTE AS and REVERT leaves no principal behind';

        SELECT
            @failure = NULL,
            @error_number = NULL,
            @session_login = NULL;
    END
    ELSE IF @phase = 3
    BEGIN
        /* The broken check batch must have failed with its own error (245), and the session must already have been the original login
           when that error reached the CATCH: the batch reverts in its own scope, and the cleanup left nothing. */
        IF @failure IS NULL
        OR @error_number IS NULL
        OR @error_number <> 245
        OR @leftover IS NULL
        OR @leftover <> 0
        OR @session_login IS NULL
        OR @session_login <> ORIGINAL_LOGIN()
        BEGIN
            SELECT
                @problem =
                    N'Case an error inside the check batch: the error was ' + ISNULL(CONVERT(nvarchar(20), @error_number), N'NULL') +
                    N' (expected 245), principals left ' + ISNULL(CONVERT(nvarchar(20), @leftover), N'NULL') +
                    N' (expected 0), the session login when the error arrived was ' + ISNULL(@session_login, N'NULL') +
                    N' (expected ' + ISNULL(ORIGINAL_LOGIN(), N'NULL') + N').';

            THROW 51095, @problem, 1;
        END;

        PRINT N'passed: an error inside the check batch reverts in the batch itself';
    END
    ELSE
    BEGIN
        IF @failure IS NOT NULL
        BEGIN
            THROW 51099, @failure, 1;
        END;

        IF @leftover IS NULL
        OR @leftover <> 0
        BEGIN
            THROW 51098, N'The test left principals with the prefix awl_pcheck_. Drop them by hand.', 1;
        END;
    END;

    SELECT
        @phase = @phase + 1;
END;

PRINT N'cases run: ' + CONVERT(nvarchar(20), @case_count);
PRINT N'ALL CASES PASSED';
