/*
The login that the morning check uses to call the run ledger. Safe to run again.

It creates a SQL login, with its user in AgentWorkflowsLab, in the role run_ledger_writer and no other role. The role has
EXECUTE on the five run_ledger procedures and no table right, so the login changes the two ledger tables only through them.

The password is the sqlcmd variable LedgerPassword. Give it in the environment of the sqlcmd process and not with -v, because
a command line is visible to every process on the machine. Stop before sqlcmd starts when the variable is empty, because the
Go sqlcmd (v1.9.0) leaves the name of an unset variable in the text and would set that text as the password:

    set LedgerPassword=<a long random password of letters and digits>
    if not defined LedgerPassword (echo Set LedgerPassword first & cmd /c exit 1) else sqlcmd -S <server> -d master -E -b -i engines/morning-check/ledger_login.sql

A run again sets the same login to the password in the variable, so this is also how the password is changed. Put the
password in the file that ledger_password_command of the runner config reads, and nowhere else.

The empty check is not in the batch that sets the password, see the comment above it. The batch after it is the second guard. It
disables the login and stops with error 50002 when the password hash of the login cannot be read, when the password is empty, or
when the password is the text of the unset variable. Run sqlcmd with -b. Without -b the guard still disables the login and
prints error 50002, but the exit code is 0 and sqlcmd goes on to the next batch, so read the output for error 50002.

A run again removes the user from any database role but run_ledger_writer. It does not remove a right granted to the user
directly or a server role of the login. The last SELECT shows the database roles and the database rights of the user and
no server role, so read it, and read sys.server_role_members for the login too.

Run it as a member of sysadmin, or as a login that has CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY
SECURED DEFINITION) and ALTER ANY LOGIN, and db_owner in AgentWorkflowsLab. The guard reads the password hash, and a login with
ALTER ANY LOGIN and db_owner alone reads it as NULL, so the guard disables the login and stops.
*/
SET NOCOUNT ON;
SET XACT_ABORT ON;
GO

IF DB_ID(N'AgentWorkflowsLab') IS NULL
BEGIN
    THROW 50001, N'The database AgentWorkflowsLab does not exist. Install the run ledger first.', 1;
END;
GO

/*The password is in this batch only as the value of PASSWORD, and a check that the variable is set is not here. It was tested on
  the lab SQL Server 2022 with an Extended Events session on sql_statement_completed and sql_batch_completed. When this batch
  had an IF that compared the password with an empty string, the session held the password in the text of that IF statement and
  in the text of the batch. When the batch had only ALTER LOGIN and CREATE LOGIN, the session did not hold it. The plan cache
  and Query Store held it in neither case. So the empty check is a step before sqlcmd, see the header. The ODBC sqlcmd also
  stops with -b for a variable that is not set. No comment here may hold the variable in its dollar and bracket form, because
  sqlcmd puts the value in there too.*/
IF EXISTS
(
    SELECT
        1/0
    FROM sys.server_principals AS sp
    WHERE sp.name = N'lab_ledger_writer'
)
BEGIN
    ALTER LOGIN
        lab_ledger_writer
    WITH
        PASSWORD = N'$(LedgerPassword)',
        DEFAULT_DATABASE = AgentWorkflowsLab;
END;
ELSE
BEGIN
    CREATE LOGIN
        lab_ledger_writer
    WITH
        PASSWORD = N'$(LedgerPassword)',
        DEFAULT_DATABASE = AgentWorkflowsLab,
        CHECK_POLICY = ON,
        CHECK_EXPIRATION = OFF;
END;
GO

/*This batch holds no password. A step before sqlcmd is the first guard against a variable that is not set, see the header, and
  this batch is the second. It stops when the password hash of the login cannot be read (a runner without CONTROL SERVER reads it
  as NULL, so the check could not be made), when the password is empty, and when the password is the text of the unset variable,
  which the Go sqlcmd leaves in the script and the ODBC sqlcmd leaves with -x. Anyone who reads this repository knows that text.
  So the batch first disables the login, so that a refusal of the next statement cannot leave it enabled (XACT_ABORT ON ends the
  batch at that error, and the disable would never run). Then it sets a random password made inside SQL Server, which it never
  prints, so that an ENABLE by hand without a real run does not open the login with a known text. Then it stops. The text is
  built in two parts so that sqlcmd does not replace it. The login stays disabled, and a run with the variable set does not enable it, so run ALTER LOGIN
  lab_ledger_writer ENABLE after the run that sets a real password.*/
DECLARE
    @message nvarchar(400) = NULL,
    @password nvarchar(128) = N'',
    @sql nvarchar(max) = N'';

SELECT
    @message =
        CASE
            WHEN sl.password_hash IS NULL
            THEN N'The runner cannot read the password hash of lab_ledger_writer, so the password was not checked and the login is now disabled. Run this script as a login with CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION), then run ALTER LOGIN lab_ledger_writer ENABLE.'
            WHEN PWDCOMPARE(N'', sl.password_hash) = 1
            THEN N'The password of lab_ledger_writer was empty, so the login is now disabled. Set LedgerPassword, run this script again, then run ALTER LOGIN lab_ledger_writer ENABLE.'
            WHEN PWDCOMPARE(N'$' + N'(LedgerPassword)', sl.password_hash) = 1
            THEN N'The password of lab_ledger_writer was the name of the variable, so the login is now disabled. Set LedgerPassword, run this script again, then run ALTER LOGIN lab_ledger_writer ENABLE.'
        END
FROM sys.sql_logins AS sl
WHERE sl.name = N'lab_ledger_writer';

IF @message IS NOT NULL
BEGIN
    ALTER LOGIN
        lab_ledger_writer
    DISABLE;

    SELECT
        @password = CONVERT(nvarchar(64), CRYPT_GEN_RANDOM(32), 2) + N'-a!';

    SELECT
        @sql = N'ALTER LOGIN lab_ledger_writer WITH PASSWORD = N''' + @password + N''';';

    EXECUTE sys.sp_executesql
        @sql;

    THROW 50002, @message, 1;
END;
GO

USE AgentWorkflowsLab;
GO

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.database_principals AS dp
    WHERE dp.name = N'lab_ledger_writer'
)
BEGIN
    CREATE USER
        lab_ledger_writer
    FOR LOGIN
        lab_ledger_writer;
END;
GO

ALTER ROLE run_ledger_writer ADD MEMBER lab_ledger_writer;
GO

/*The user is a member of the writer role only. A database role it joined by hand is removed, so a run again restores the rights.
  A direct right is not removed and the last SELECT shows it. A server role of the login is not removed and not shown.*/
DECLARE
    @drop nvarchar(max) = N'';

SELECT
    @drop +=
        N'ALTER ROLE ' + QUOTENAME(r.name) + N' DROP MEMBER lab_ledger_writer;' + NCHAR(10)
FROM sys.database_role_members AS drm
JOIN sys.database_principals AS r
  ON r.principal_id = drm.role_principal_id
JOIN sys.database_principals AS m
  ON m.principal_id = drm.member_principal_id
WHERE m.name = N'lab_ledger_writer'
AND   r.name <> N'run_ledger_writer';

EXECUTE sys.sp_executesql
    @drop;
GO

SELECT
    status = 'ok',
    user_name = dp.name,
    kind = 'role',
    detail = CONVERT(nvarchar(400), r.name) COLLATE DATABASE_DEFAULT
FROM sys.database_principals AS dp
JOIN sys.database_role_members AS drm
  ON drm.member_principal_id = dp.principal_id
JOIN sys.database_principals AS r
  ON r.principal_id = drm.role_principal_id
WHERE dp.name = N'lab_ledger_writer'
UNION ALL
SELECT
    status = 'ok',
    user_name = dp.name,
    kind = 'permission',
    detail =
        CONVERT
        (
            nvarchar(400),
            perm.state_desc + N' ' + perm.permission_name + N' ON ' + perm.class_desc +
            COALESCE
            (
                N' ' +
                CASE perm.class
                    WHEN 1 THEN OBJECT_SCHEMA_NAME(perm.major_id) + N'.' + OBJECT_NAME(perm.major_id)
                    WHEN 3 THEN SCHEMA_NAME(perm.major_id)
                    WHEN 4 THEN USER_NAME(perm.major_id)
                END,
                N''
            )
        ) COLLATE DATABASE_DEFAULT
FROM sys.database_principals AS dp
JOIN sys.database_permissions AS perm
  ON perm.grantee_principal_id = dp.principal_id
WHERE dp.name = N'lab_ledger_writer';
GO
