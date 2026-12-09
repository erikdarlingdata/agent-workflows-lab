/*
Install the login that fix-test runs as.

Run it as a login that can create logins and users and read password hashes, on the instance that holds the copy:

    set fix_test_password=<a password you generated, with no single quote and no dollar sign>
    sqlcmd -S <your test instance> -E -b -i components/fix-test/install.sql -v copy_db=<the copy> agents_principal=<user or role>

The password is a sqlcmd variable. Pass it in the environment, as above, and not with -v, so
that it is never on a command line. agents_principal is the database user or role in the copy
that the agents' own login works as. It is the principal that must not be able to change the
harness.

What it does:
    1. Refuses to run unless the copy has the extended property agent_workflows_copy, with the
       value <this instance>/<the copy> that the README gives, and agents_principal exists in
       the copy, and dbo.CompareQueryVariants (course 1, module 06a) is installed in it, and it
       names no server, no database (any database name) and no user object of the copy (by a
       one-part or a two-part name) in sys.sql_expression_dependencies. The hash of the harness
       covers only its own text, so an object that it calls could be changed by the agents'
       principal (db_ddladmin) and would run through the ownership chain.
       Deny first, grant last (#111): when the copy has the user fix_test, a DENY EXECUTE on the
       harness to it comes before anything else is changed, and also in the refusal of step 1 for
       a harness that names an object, and again at the end of the batch that makes the user (a user
       made by this run was not there to deny at the start, and is a member of public, #137). The
       GRANT of EXECUTE is the last batch of the script. So
       an install that stops anywhere in between, or is refused, leaves the step refused by its
       own check 11, whatever an earlier install, a grant WITH GRANT OPTION or a grant to public
       gave. A DENY to the user wins over a grant to public or to a role.
    2. Creates the login fix_test, or sets its password again when it exists. The password is only the value of PASSWORD in a
       plain CREATE LOGIN or ALTER LOGIN, so that no batch that SQL Server records holds it (#472). The batch after it refuses an
       empty password, and the text of an unset variable that the Go sqlcmd leaves in the script, with error 50008: it compares
       the password hash of the login (PWDCOMPARE), disables the login and sets a random password (#148). So the login that runs
       this script needs CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION) to read the hash.
    3. Creates the user fix_test in the copy, or points an existing user at the login.
    4. Adds the user to db_datareader.
    5. Grants VIEW DEFINITION on dbo.CompareQueryVariants to fix_test, and denies ALTER to it.
       The EXECUTE comes in the last batch, after every check.
    6. Denies ALTER, CONTROL and TAKE OWNERSHIP on dbo.CompareQueryVariants to
       agents_principal, so that the agents cannot replace the harness.
       Then it refuses (after steps 2 to 6, which stay in place) when fix_test holds a right that
       changes something on an object that a DENY VIEW DEFINITION hides from it, because the step
       finds objects through sys.objects, which shows the login only what it can see. Before it
       refuses, EXECUTE on the harness stays denied to fix_test, so the step's own check 11 refuses
       every run until an install that finishes grants it.
    7. Prints the SHA-256 of the harness. Put it in config.harness_sha256: the step refuses a
       harness whose text has changed since this run. Next to it, prints whether the harness was
       made with QUOTED_IDENTIFIER and ANSI_NULLS on (yes or no): the live cases need both on, and
       the hash does not cover them (#221).
    8. Prints what it found for fix_test: whether the login is disabled, its CHECK_POLICY, its
       server roles and server permissions other than CONNECT SQL, the roles of the user and
       every grant other than EXECUTE on the harness, by object, schema or column.
    9. Grants EXECUTE on dbo.CompareQueryVariants to fix_test, in the last batch.

It sets nothing on any other database, and it gives the login no server permission and no
right to change data. A rerun makes those states true again, and it does not undo anything
else: a role or a grant that fix_test got earlier stays. The step refuses a login that has
one, so remove it by hand.
The login is created with CHECK_POLICY ON, so the password must pass the Windows password
policy of the instance. Run it again after a fresh install of the harness, because a dropped
procedure takes its grants with it, and put the new hash in the config.
*/
:on error exit
GO

SET NOCOUNT ON;
GO

/*
Check the copy first, so that a wrong database name creates nothing
*/
IF DB_ID(N'$(copy_db)') IS NULL
BEGIN
    THROW 50001, N'The database $(copy_db) does not exist.', 1;
END;
GO

IF NOT EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.extended_properties AS ep
    WHERE ep.class = 0
    AND   ep.name = N'agent_workflows_copy'
)
BEGIN
    THROW 50002, N'The database $(copy_db) has no extended property agent_workflows_copy, so it is not marked as a copy. Set it on the copy and run this again.', 1;
END;
GO

/*
The marker travels in a backup, so it names the instance and the database it was set on.
A copy restored on another instance, or under another name, has to be marked again.
*/
IF NOT EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.extended_properties AS ep
    WHERE ep.class = 0
    AND   ep.name = N'agent_workflows_copy'
    AND   CONVERT(nvarchar(4000), ep.value) COLLATE Latin1_General_100_BIN2 =
              CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME(DB_ID(N'$(copy_db)'))
)
BEGIN
    THROW 50004, N'The extended property agent_workflows_copy on $(copy_db) is not <this instance>/<the copy>. Set it again with that value and run this again.', 1;
END;
GO

IF OBJECT_ID(N'[$(copy_db)].dbo.CompareQueryVariants', N'P') IS NULL
BEGIN
    THROW 50003, N'dbo.CompareQueryVariants is not in $(copy_db). Install it from course 1, module 06a, on the copy first.', 1;
END;
GO

IF NOT EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.database_principals AS dp
    WHERE dp.name = N'$(agents_principal)'
)
BEGIN
    THROW 50005, N'$(agents_principal) is not a user or a role in $(copy_db).', 1;
END;
GO

/*
The hash that the step compares is the hash of the text of the harness only. A function or a view that the
harness calls is not in it, and the agents' principal holds db_ddladmin, so it could change that object and
the change would run with the harness. The harness contract is that it calls no object of the copy.
A row of sys.sql_expression_dependencies is refused in four cases (#93 N1):
  1. it names a server (a four-part name),
  2. it names a database (a three-part name), whatever the database,
  3. it has no database name and its referenced_id is a user object (a two-part name of an object that exists),
  4. it has no database name and no referenced_id, and its referenced_entity_name is the name of a user object of
     the copy. A one-part name after EXECUTE (EXECUTE awl_helper;) is this row, with is_caller_dependent 1: at run
     time the call finds dbo.awl_helper through the ownership chain, and the agents' principal can change it.
The fourth case matches the name alone, in any schema, so it can refuse a harness that has a row for a name that
only looks like an object of the copy. The course harness has one row, for a name that is no object of the copy.
Not seen, because they have no row there: dynamic SQL in the harness and a procedure name in a variable
(EXECUTE @name;, measured on the SQL Server 2025 that the live cases ran on: no row, #111), which run with the
login's own rights or through the ownership chain, where the approver's reading of the harness text is the guard,
a four-part name through a linked server (no row on the
SQL Server 2025 that the live cases ran on, and check 10 of the step refuses an instance with a linked server),
and a two-part name of an object that is made after this runs.
*/
IF EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.sql_expression_dependencies AS d
    LEFT JOIN [$(copy_db)].sys.objects AS o
      ON o.object_id = d.referenced_id
    WHERE d.referencing_id = OBJECT_ID(N'[$(copy_db)].dbo.CompareQueryVariants')
    AND
    (
        d.referenced_server_name IS NOT NULL
        OR d.referenced_database_name IS NOT NULL
        OR
        (
            d.referenced_database_name IS NULL
            AND o.is_ms_shipped = 0
        )
        OR
        (
            d.referenced_database_name IS NULL
            AND d.referenced_id IS NULL
            AND EXISTS
                (
                    SELECT
                        1/0
                    FROM [$(copy_db)].sys.objects AS u
                    WHERE u.name = d.referenced_entity_name
                    AND   u.is_ms_shipped = 0
                )
        )
    )
)
BEGIN
    /*
    A rerun that is refused here must not leave the EXECUTE of an earlier install with fix_test (#111). The DENY wins over a grant
    to the user, with or without a grant option (CASCADE), and over a grant to public or to a role.
    */
    IF EXISTS
    (
        SELECT
            1/0
        FROM [$(copy_db)].sys.database_principals AS dp
        WHERE dp.name = N'fix_test'
    )
    BEGIN
        EXECUTE [$(copy_db)].sys.sp_executesql
            N'DENY EXECUTE ON dbo.CompareQueryVariants TO [fix_test] CASCADE;';
    END;

    THROW 50006, N'dbo.CompareQueryVariants names a user object of $(copy_db), or an object in another database or on another server, in sys.sql_expression_dependencies. A change to that object would run with the harness, and the hash covers only the harness. Make the harness call no object of the copy and run this again.', 1;
END;
GO

/*
Deny first, grant last (#111). From here the script changes things, so EXECUTE on the harness is denied to fix_test before any of
them, when the user exists. A stop anywhere before the GRANT in the last batch (a password that the policy refuses, a failed
EXECUTE AS, the refusal below) then leaves check 11 of the step refusing every run. CASCADE is needed when the user holds the
right WITH GRANT OPTION, and a DENY to the user wins over a grant to public or to a role. The GRANT of the last batch replaces it.
*/
IF EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.database_principals AS dp
    WHERE dp.name = N'fix_test'
)
BEGIN
    EXECUTE [$(copy_db)].sys.sp_executesql
        N'DENY EXECUTE ON dbo.CompareQueryVariants TO [fix_test] CASCADE;';
END;
GO

/*
The login: created, or given the password again (#472).
The password is in the next batch only as the value of PASSWORD, in a plain CREATE LOGIN or ALTER LOGIN, and the batch holds no other
statement that reads it. SQL Server keeps a password out of the text it records only for a statement that it knows is a login statement.
A batch that compared the password, built the login statement in a string for sp_executesql, or declared a variable for it, was kept
whole, with the password in it, in the plan cache and in an Extended Events session that records statement or batch text. The ledger
login script (engines/morning-check/ledger_login.sql) measured the Extended Events half of this on the lab SQL Server 2022. So the test of an empty or unset
password is not in this batch, and the batch after it is the guard: it reads the password hash of the login, with PWDCOMPARE, and
does not read the password itself.

sqlcmd puts the password into the literal before T-SQL runs, so a single quote in it ends the literal there. A crafted value can end both
PASSWORD literals of this batch and add a statement between them, and that statement runs with the rights of the installer, so the batch can
also succeed with a statement added. The rule in the README (no single quote, no dollar sign) is the only guard, and the batch has no REPLACE
to double a quote. The value is the installer's own environment, so it gives nothing that the installer cannot already do.

A variable that is not set is a stop with the ODBC sqlcmd, and text in the script with the Go sqlcmd: it prints that the variable
is not defined and runs the batch with the reference as it was written, so the login would get that text as its password, and
this repository prints it (#148). The guard batch after this one refuses it, an empty password, and a password of only spaces, with
error 50008. The ALTER LOGIN branch keeps the CHECK_POLICY of a login that was there before, so a login with CHECK_POLICY OFF takes a password
of only spaces, and the guard is what refuses it. No comment
here may hold the variable in its dollar and bracket form, because sqlcmd puts the value in there too.
*/
IF EXISTS
(
    SELECT
        1/0
    FROM sys.server_principals AS sp
    WHERE sp.name = N'fix_test'
)
BEGIN
    ALTER LOGIN
        [fix_test]
    WITH
        PASSWORD = N'$(fix_test_password)';
END;
ELSE
BEGIN
    CREATE LOGIN
        [fix_test]
    WITH
        PASSWORD = N'$(fix_test_password)',
        CHECK_POLICY = ON,
        CHECK_EXPIRATION = OFF;
END;
GO

/*
The guard (#148, #472). This batch holds no password. It refuses an empty password, a password of only spaces (from one to 128 of them,
the longest that SQL Server takes, compared with PWDCOMPARE on a numbers row source) and the text of an unset variable, as the guard of the
ledger login script does for the first and the last. It stops when the password hash of the login cannot be read (a runner without CONTROL SERVER, or from
SQL Server 2022 VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION, reads it as NULL, so the check could not be made), when the password is
empty, and when the password is the text of the unset variable, which anyone who reads this repository knows. Then it disables the login,
so that a refusal of the next statement cannot leave it enabled, sets a random password that is made inside SQL Server and never
printed, so that an ENABLE by hand does not open the login with a known text, and stops with error 50008. The text is built in two parts
so that sqlcmd does not replace it. The start DENY stays in place, as for every other stop, and the login stays disabled: run ALTER LOGIN
fix_test ENABLE after the run that sets a real password.
*/
DECLARE
    @message nvarchar(400) = NULL,
    @password nvarchar(128) = N'',
    @sql nvarchar(max) = N'';

SELECT
    @message =
        CASE
            WHEN sl.password_hash IS NULL
            THEN N'The runner cannot read the password hash of fix_test, so the password was not checked and the login is now disabled. Run this script as a login with CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION), set the variable fix_test_password in the environment, and run this again.'
            WHEN PWDCOMPARE(N'', sl.password_hash) = 1
            THEN N'The password of fix_test is not set, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that is not empty, run this again, then run ALTER LOGIN fix_test ENABLE.'
            WHEN EXISTS
                 (
                     SELECT
                         1/0
                     FROM
                     (
                         SELECT TOP (128)
                             n = ROW_NUMBER() OVER (ORDER BY ac.object_id, ac.column_id)
                         FROM sys.all_columns AS ac
                     ) AS numbers
                     WHERE PWDCOMPARE(SPACE(numbers.n), sl.password_hash) = 1
                 )
            THEN N'The password of fix_test is only spaces, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that has a character other than a space, run this again, then run ALTER LOGIN fix_test ENABLE.'
            WHEN PWDCOMPARE(N'$' + N'(fix_test_password)', sl.password_hash) = 1
            THEN N'The password of fix_test is not set, so the login is now disabled. Set the variable fix_test_password in the environment, with a value that is not empty, run this again, then run ALTER LOGIN fix_test ENABLE.'
        END
FROM sys.sql_logins AS sl
WHERE sl.name = N'fix_test';

IF @message IS NOT NULL
BEGIN
    ALTER LOGIN
        [fix_test]
    DISABLE;

    SELECT
        @password = CONVERT(nvarchar(64), CRYPT_GEN_RANDOM(32), 2) + N'-a!';

    SELECT
        @sql = N'ALTER LOGIN [fix_test] WITH PASSWORD = N''' + @password + N''';';

    EXECUTE sys.sp_executesql
        @sql;

    THROW 50008, @message, 1;
END;
GO

/*
The user, the read role and the harness grants, in the copy only
*/
USE [$(copy_db)];
GO

IF USER_ID(N'fix_test') IS NULL
BEGIN
    CREATE USER [fix_test] FOR LOGIN [fix_test];
END;
ELSE
BEGIN
    ALTER USER [fix_test] WITH LOGIN = [fix_test];
END;

/*
A user that was made just now is a member of public, and the start of the changes had no user to deny (the user was not there, or was dropped
and is made again here). So a grant of EXECUTE to public would reach it from this point on, and an install that stops after this batch (the 50007
refusal) would leave the step able to run. The DENY comes before anything else of the user is set up, and the GRANT of the last batch replaces it (#137).
*/
DENY EXECUTE ON dbo.CompareQueryVariants TO [fix_test] CASCADE;
GO

ALTER ROLE db_datareader ADD MEMBER [fix_test];
GO

/*
fix_test reads the definition of the harness, so that the step can check it, and it cannot alter it. It runs the harness
only after the last batch of this script, which grants EXECUTE (#111).
The agents' principal cannot alter, take or control it, so the text that the hash names is the text that runs.
*/
GRANT VIEW DEFINITION ON dbo.CompareQueryVariants TO [fix_test];
DENY ALTER ON dbo.CompareQueryVariants TO [fix_test];
DENY ALTER ON dbo.CompareQueryVariants TO [$(agents_principal)];
DENY CONTROL ON dbo.CompareQueryVariants TO [$(agents_principal)];
DENY TAKE OWNERSHIP ON dbo.CompareQueryVariants TO [$(agents_principal)];
GO

/*
A DENY VIEW DEFINITION hides an object from sys.objects and sys.columns for fix_test, while a grant of UPDATE or EXECUTE on it
still works, and the step finds the objects that it counts in sys.objects. So an object that holds a right that changes
something and that fix_test cannot see would not be counted. The objects are listed here as the login that runs this
script, and then looked at as fix_test. An object that fix_test cannot see and has no such right on is no risk, and is not refused.
The step does not see a DENY that is made after this runs: run this again after a change of rights in the copy.
*/
CREATE TABLE
    #objects
(
    object_id integer NOT NULL,
    full_name nvarchar(517) NOT NULL
);

CREATE TABLE
    #columns
(
    object_id integer NOT NULL,
    column_name sysname NOT NULL
);

INSERT
    #objects
WITH
    (TABLOCK)
(
    object_id,
    full_name
)
SELECT
    o.object_id,
    full_name = QUOTENAME(SCHEMA_NAME(o.schema_id)) + N'.' + QUOTENAME(o.name)
FROM sys.objects AS o
WHERE o.is_ms_shipped = 0
AND   o.parent_object_id = 0;

INSERT
    #columns
WITH
    (TABLOCK)
(
    object_id,
    column_name
)
SELECT
    c.object_id,
    c.name
FROM sys.columns AS c
JOIN #objects AS a
  ON a.object_id = c.object_id;

DECLARE
    @hidden bigint = 0,
    @hidden_name nvarchar(517) = N'';

EXECUTE AS USER = N'fix_test';

SELECT
    @hidden = COUNT_BIG(*),
    @hidden_name = ISNULL(MIN(a.full_name), N'')
FROM #objects AS a
WHERE NOT EXISTS
(
    SELECT
        1/0
    FROM sys.objects AS v
    WHERE v.object_id = a.object_id
)
AND
(
    (
        a.object_id <> OBJECT_ID(N'dbo.CompareQueryVariants')
        AND HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1
    )
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'INSERT') = 1
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE') = 1
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'DELETE') = 1
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'ALTER') = 1
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'CONTROL') = 1
    OR HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'TAKE OWNERSHIP') = 1
    OR EXISTS
       (
           SELECT
               1/0
           FROM #columns AS c
           WHERE c.object_id = a.object_id
           AND   HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'UPDATE', c.column_name, N'COLUMN') = 1
       )
);

REVERT;

IF @hidden > 0
BEGIN
    /*
    The refused install leaves steps 2 to 6 in place, so fix_test would run the step on a copy with a right that the step
    cannot see, if it held EXECUTE. It does not: the DENY at the start of the changes is still in force, and the GRANT is in the
    last batch, which this THROW never reaches (#93 N2, #111). Check 11 of the step refuses every run until an install finishes.
    */
    DECLARE
        @message nvarchar(2048) =
            N'fix_test holds a right that can change data on ' + CONVERT(nvarchar(20), @hidden)
            + N' object(s) in $(copy_db) that it cannot see, for example ' + @hidden_name
            + N'. A DENY VIEW DEFINITION hides an object from the step''s check, and the right on it still works. Remove the DENY or the right and run this again.';

    THROW 50007, @message, 1;
END;
GO

/*
The hash to put in config.harness_sha256, and the two settings that the hash does not cover (#221).
The live cases need both on: a harness made without sqlcmd -I has QUOTED_IDENTIFIER off.
*/
SELECT
    harness_sha256 = CONVERT(varchar(64), HASHBYTES('SHA2_256', OBJECT_DEFINITION(OBJECT_ID(N'dbo.CompareQueryVariants'))), 2),
    quoted_identifier_on = CASE m.uses_quoted_identifier WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END,
    ansi_nulls_on = CASE m.uses_ansi_nulls WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END
FROM sys.sql_modules AS m
WHERE m.object_id = OBJECT_ID(N'dbo.CompareQueryVariants');
GO

/*
What the run found, because a login or a user named fix_test that was there before is reused as it is.
The login should not be disabled and should have CHECK_POLICY on, no server role and no server permission (the third and
fourth result sets are empty). The user should be in db_datareader only.
Its other grants should be the CONNECT of the database, VIEW DEFINITION on the harness and the DENY ALTER above, and nothing else.
A grant on a schema (class SCHEMA) shows the schema, and a grant on a column shows the object and the column.
Remove anything else by hand, because the step refuses a login that has it.
*/
SELECT
    login_name = sp.name,
    login_is_disabled = sp.is_disabled,
    check_policy_on = sl.is_policy_checked
FROM sys.server_principals AS sp
JOIN sys.sql_logins AS sl
  ON sl.principal_id = sp.principal_id
WHERE sp.name = N'fix_test';

SELECT
    user_name = m.name,
    role_name = r.name
FROM sys.database_role_members AS drm
JOIN sys.database_principals AS m
  ON m.principal_id = drm.member_principal_id
JOIN sys.database_principals AS r
  ON r.principal_id = drm.role_principal_id
WHERE m.name = N'fix_test';

SELECT
    login_name = sp.name,
    server_role = r.name
FROM sys.server_role_members AS srm
JOIN sys.server_principals AS sp
  ON sp.principal_id = srm.member_principal_id
JOIN sys.server_principals AS r
  ON r.principal_id = srm.role_principal_id
WHERE sp.name = N'fix_test';

SELECT
    grantee = sp.name,
    permission = p.permission_name,
    state = p.state_desc,
    class = p.class_desc
FROM sys.server_permissions AS p
JOIN sys.server_principals AS sp
  ON sp.principal_id = p.grantee_principal_id
WHERE sp.name = N'fix_test'
AND   NOT
(
    p.class = 100
    AND p.permission_name = N'CONNECT SQL'
);

SELECT
    grantee = gp.name,
    permission = dp.permission_name,
    state = dp.state_desc,
    class = dp.class_desc,
    object_name =
        CASE
            WHEN dp.class = 1
            THEN QUOTENAME(OBJECT_SCHEMA_NAME(dp.major_id)) + N'.' + QUOTENAME(OBJECT_NAME(dp.major_id))
            WHEN dp.class = 3
            THEN QUOTENAME(SCHEMA_NAME(dp.major_id))
        END,
    column_name =
        CASE
            WHEN dp.class = 1
            AND  dp.minor_id > 0
            THEN COL_NAME(dp.major_id, dp.minor_id)
        END
FROM sys.database_permissions AS dp
JOIN sys.database_principals AS gp
  ON gp.principal_id = dp.grantee_principal_id
WHERE gp.name = N'fix_test'
AND   NOT
(
    dp.class = 1
    AND dp.major_id = OBJECT_ID(N'dbo.CompareQueryVariants')
    AND dp.permission_name = N'EXECUTE'
);
GO

/*
The last batch: fix_test may run the harness only when every check above has passed (#111). It replaces the DENY of the start
of the changes, with no grant option.
*/
GRANT EXECUTE ON dbo.CompareQueryVariants TO [fix_test];
GO
