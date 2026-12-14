/*
Install the login that fix-test runs as.

Run it as a login that can create logins and users, read password hashes and change rights in master and in the copy (a sysadmin), on the instance that holds the copy:

    set fix_test_password=<a password you generated, with no single quote and no dollar sign>
    sqlcmd -S <your test instance> -E -b -i components/fix-test/install.sql -v copy_db=<the copy> agents_principal=<user or role> retake_snapshot=0

The password is a sqlcmd variable. Pass it in the environment, as above, and not with -v, so
that it is never on a command line. agents_principal is the database user or role in the copy
that the agents' own login works as. It is the principal that must not be able to change the
procedure.

The procedure is sp_CompareQueryVariants of the DarlingData repository, installed in master with sqlcmd -I (QUOTED_IDENTIFIER and
ANSI_NULLS on). The step calls it as dbo.sp_CompareQueryVariants from the copy: SQL Server finds a procedure named sp_ in master from any
database and runs it in the context of the caller, so the variants run in the copy. It has no database parameter, so a three-part call
would run them in master.

What it does:
    1. Refuses to run unless the copy has the extended property agent_workflows_copy, with the
       value <this instance>/<the copy> that the README gives, and agents_principal exists in
       the copy, and master.dbo.sp_CompareQueryVariants is installed with QUOTED_IDENTIFIER and ANSI_NULLS on, and it
       names no server, no database (any database name) and no user object (by a
       one-part or a two-part name) in sys.sql_expression_dependencies. The hash of the procedure
       covers only its own text, so an object that it calls could be changed and
       would run through the ownership chain. The procedure has two rows there, for the aliases r and t, with no object behind them. The
       fourth case of the check below matches such a name against the user objects of the copy, so a copy that holds a user object named r or t
       is refused.
       Deny first, grant last (#111): when the copy has the user fix_test, a database-level DENY EXECUTE to it in the copy and a DENY
       EXECUTE on the procedure to its user in master come before anything else is changed, and also in the refusal of step 1 for
       a procedure that names an object, and again at the end of the batch that makes the user (a user
       made by this run was not there to deny at the start, and is a member of public, #137). The
       GRANT of EXECUTE is the last batch of the script. So
       an install that stops anywhere in between, or is refused, leaves the step refused by its
       own check on the right to execute the procedure, whatever an earlier install, a grant WITH GRANT OPTION or a grant to public
       gave. A DENY to the user wins over a grant to public or to a role.
       The database-level DENY EXECUTE in the copy is the guarantee that fix_test cannot run a local object named
       dbo.sp_CompareQueryVariants (a procedure, a renamed procedure or a synonym that the agents' principal, which holds db_ddladmin,
       made): the name would be found in the copy before master, and a DENY beats every grant, whenever it was made. The refusal of a
       copy that holds an object of that name, in the batch after the first DENY, is the readable early stop and not the guarantee.
       The same batch denies CREATE SYNONYM to the agents' principal in the copy, so that no synonym can be made after the checks of the step's
       batch, which run once before the harness: a synonym for a #cqv_ temp table of the harness would let a wrong variant match. The proof in
       step 6 reads CREATE SYNONYM in the copy as each agents' login. The same batch denies CREATE SCHEMA and ALTER ANY DATABASE DDL TRIGGER to it (#391), which
       db_ddladmin holds: with CREATE SCHEMA the agents make a schema of their own and a table in it, SWITCH the storage of a table of the snapshot into
       it, change the rows with the owner's rights and SWITCH it back with the hobt_id and the row count unchanged, and a database DDL trigger that they
       made would fire on the GRANT and DENY of this script, run as the admin. Step 6 reads both as each agents' login too.
       Before the first statement that the script runs in the copy, of any kind, a batch reads sys.triggers where parent_class = 0 and stops with error 50015 when the
       copy holds a database DDL trigger, enabled or disabled, other than fix_test_no_switch with exactly the definition that this script makes (the SHA-256 of
       sys.sql_modules.definition is compared), because such a trigger would fire on the script's own DENY, GRANT and CREATE TRIGGER as the admin (#391).
       The message names each trigger and says to read and remove it, then run the install again.
    2. Creates the login fix_test, or sets its password again when it exists. The password is only the value of PASSWORD in a
       plain CREATE LOGIN or ALTER LOGIN, so that no batch that SQL Server records holds it (#472). The batch after it refuses an
       empty password, and the text of an unset variable that the Go sqlcmd leaves in the script, with error 50008: it compares
       the password hash of the login (PWDCOMPARE), disables the login and sets a random password (#148). So the login that runs
       this script needs CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION) to read the hash.
    3. Creates the user fix_test in the copy and in master, or points an existing user at the login.
    4. Adds the user to db_datareader in the copy.
    5. Grants VIEW DEFINITION on the procedure to fix_test in master, and denies ALTER to it.
       The EXECUTE comes in the last batch, after every check.
    6. Denies ALTER, CONTROL and TAKE OWNERSHIP on the procedure in master to a user of every login that maps to
       agents_principal (a user: its login; a role: the logins of its members, nested roles included), so that the agents cannot replace
       the procedure. The agents' principal is a user of the copy only, and its login reaches master as guest, so each of these logins
       gets a user in master when it has none. Then it proves the DENY: it runs HAS_PERMS_BY_NAME on the procedure as each login
       (EXECUTE AS LOGIN) for ALTER, CONTROL and TAKE OWNERSHIP, CONTROL on master and CREATE SYNONYM, CREATE SCHEMA and ALTER ANY DATABASE DDL TRIGGER in the copy, and stops with error 50011
       when any is 1 (a login that is a sysadmin, or one that a DENY does not reach). It then stops with error 50013 when the agents' principal, or a role
       that it is a member of other than a fixed database role, owns a schema or an object (sys.objects.principal_id set) in the copy, because a DENY of CREATE
       SCHEMA does not take a schema that was made before it (the proof is below the proof of the snapshot table).
       It then creates the database DDL trigger fix_test_no_switch in the copy, as the admin that runs this script (owned by dbo), which refuses every ALTER TABLE ... SWITCH
       in the copy with error 50014: a table of dbo that is switched out into an empty twin of its own, rewritten there by DDL alone (a column added with a default and
       dropped, a column dropped and another renamed) and switched back, changes its values with no write of a row, and its hobt_id and row count read as before. The word SWITCH in
       any letter case anywhere in the text of an ALTER TABLE is refused, also in a name (a false refusal that the README states). The snapshot holds the trigger.
       Then it refuses (after steps 2 to 6, which stay in place) when fix_test holds a right that
       changes something on an object that a DENY VIEW DEFINITION hides from it, because the step
       finds objects through sys.objects, which shows the login only what it can see. Before it
       refuses, EXECUTE on the procedure stays denied to fix_test, so the step's own check refuses
       every run until an install that finishes grants it.
    7. Prints the SHA-256 of the procedure, read from master.sys.sql_modules. Put it in config.harness_sha256: the step refuses a
       procedure whose text has changed since this run. Next to it, prints whether the procedure was
       made with QUOTED_IDENTIFIER and ANSI_NULLS on (yes or no): the live cases need both on, and
       the hash does not cover them (#221).
    8. Prints what it found for fix_test: whether the login is disabled, its CHECK_POLICY, its
       server roles and server permissions other than CONNECT SQL, the roles of the user and
       every grant other than EXECUTE on the procedure, by object, schema or column, in the copy and in master.
    9. Grants EXECUTE on dbo.sp_CompareQueryVariants in master to fix_test, in the last batch.
   10. Makes master.dbo.fix_test_copy_catalog next to the procedure and gives SELECT on it to fix_test's user in master and to nobody else
       (#391). Grants fix_test VIEW DEFINITION on the copy (metadata only), because without it fix_test does not see user types, XML schema
       collections, sequences, procedures and functions, or the definition of any module, so it could not read what the snapshot holds. The
       proof of step 6 then reads INSERT, UPDATE, DELETE, ALTER and CONTROL on that table as each agents' login, and stops with error 50012
       when any is 1.
   11. Writes the snapshot of the copy (see below) when the table holds no row for this copy's name and create_date, or when
       retake_snapshot is 1. The variable has no default: sqlcmd takes a value that :setvar gives over a value of -v, and stops on a variable
       that is not defined, so pass retake_snapshot=0 for an ordinary run and retake_snapshot=1 to take the snapshot again.

The snapshot is the catalog of the copy as it is when this runs: each user object (schema, name, type, object_id, create_date), the columns of each
table and view, a hash of each module's definition, the row count of each heap or clustered index, and the schemas, user types, XML schema
collections, partition functions and schemes, sequences, synonyms, extended properties and database DDL triggers (name, is_disabled and the hash of the definition). It is the baseline that the step compares the copy
with (part 2 of #391), because the agents' principal holds db_ddladmin and can change what the step reads. A rerun on the same copy does not take
it again, since the changes of the agents since the first run would then be the baseline; a copy that is made again has a new create_date and gets its own.

It sets nothing on any other database, and it gives the login no server permission and no
right to change data. A rerun makes those states true again, and it does not undo anything
else: a role or a grant that fix_test got earlier stays. The step refuses a login that has
one, so remove it by hand. A login that is added to agents_principal after this runs is not covered until it runs again.
The login is created with CHECK_POLICY ON, so the password must pass the Windows password
policy of the instance. Run it again after a fresh install of the procedure, because a dropped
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

IF OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P') IS NULL
BEGIN
    THROW 50003, N'sp_CompareQueryVariants is not in master. Install it from the DarlingData repository in master, with sqlcmd -I, first.', 1;
END;
GO

/*
The procedure runs its variants with the settings it was made with, and its text needs QUOTED_IDENTIFIER and ANSI_NULLS on: sqlcmd -I.
The hash covers neither (#221).
*/
IF EXISTS
(
    SELECT
        1/0
    FROM [master].sys.sql_modules AS m
    WHERE m.object_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')
    AND
    (
        m.uses_quoted_identifier = 0
        OR m.uses_ansi_nulls = 0
    )
)
BEGIN
    THROW 50009, N'sp_CompareQueryVariants in master was made with QUOTED_IDENTIFIER or ANSI_NULLS off. Install it again with sqlcmd -I.', 1;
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
The proof that the copy holds no database DDL trigger of its own (#391, round 2). This is the first batch that reads the copy for this purpose and it comes before
the first statement that the script runs in the copy, of any kind: the DENY, GRANT and CREATE TRIGGER statements below are database DDL events, and a
database DDL trigger that is already in the copy, made by the agents' principal while it held db_ddladmin, fires on each of them with the identity and the rights
of the admin who runs this script. The DENY of ALTER ANY DATABASE DDL TRIGGER below stops new ones only. The proof of the owners does not see one (a database DDL
trigger has no owner in sys.objects), and the snapshot would take it as the baseline. The batch reads sys.triggers where parent_class = 0 (a SELECT fires nothing)
and stops with error 50015, naming each trigger, when it holds any database DDL trigger, enabled or disabled, other than fix_test_no_switch with exactly the
definition that this script makes: the SHA-256 of sys.sql_modules.definition is compared with that of the text below, since a trigger can be made under that name
before the first install. A rerun over the trigger of an earlier install passes. The text of the trigger is kept here once, in the temp table #fix_test_no_switch,
and the batch that makes the trigger reads it from there. It is a plain CREATE TRIGGER, so it is what sys.sql_modules.definition holds (measured: SQL Server stores CREATE OR ALTER TRIGGER with the words OR ALTER blanked, so that text would not be what the hash compares). The batch that makes the trigger runs it only when the copy has no trigger of that name, and enables the one that is there otherwise, so that a rerun keeps the object_id that the snapshot holds.
*/
DECLARE
    @no_switch nvarchar(max) = N'CREATE TRIGGER fix_test_no_switch
ON DATABASE
FOR ALTER_TABLE
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE
        @event nvarchar(max) = CONVERT(nvarchar(max), EVENTDATA());

    IF CHARINDEX
       (
           N''switch'',
           SUBSTRING(@event, ISNULL(NULLIF(CHARINDEX(N''<CommandText>'', @event), 0), 1), 2147483647) COLLATE Latin1_General_100_CI_AS
       ) > 0
    BEGIN
        ROLLBACK TRANSACTION;
        THROW 50014, N''ALTER TABLE ... SWITCH is refused in this copy by the trigger fix_test_no_switch (fix-test install.sql). A table that is switched into a twin of its own, rewritten there by DDL and switched back keeps its hobt_id and its row count, so the compare of the snapshot cannot see that its values changed. A name that holds the word switch is refused too.'', 1;
    END;
END;',
    @found nvarchar(max),
    @message nvarchar(2048);

CREATE TABLE
    #fix_test_no_switch
(
    definition nvarchar(max) NOT NULL
);

INSERT INTO
    #fix_test_no_switch
(
    definition
)
VALUES
(
    @no_switch
);

SELECT
    @found = STRING_AGG(CONVERT(nvarchar(max), tr.name + CASE WHEN tr.is_disabled = 1 THEN N' (disabled)' ELSE N' (enabled)' END), N', ')
FROM [$(copy_db)].sys.triggers AS tr
LEFT JOIN [$(copy_db)].sys.sql_modules AS sm
  ON sm.object_id = tr.object_id
WHERE tr.parent_class = 0
AND
(
    tr.name COLLATE Latin1_General_100_BIN2 <> N'fix_test_no_switch'
    OR ISNULL(HASHBYTES('SHA2_256', sm.definition), 0x00) <> HASHBYTES('SHA2_256', @no_switch)
);

IF @found IS NOT NULL
BEGIN
    SELECT
        @message = N'$(copy_db) holds a database DDL trigger that this script did not make: ' + LEFT(@found, 1200)
                 + N'. It would fire on each statement that this script runs in the copy, with the rights of the admin who runs it. Read it and remove it (DROP TRIGGER <name> ON DATABASE, or put back the text that this script makes for fix_test_no_switch), then run the install again. Nothing was changed.';

    THROW 50015, @message, 1;
END;
GO

/*
The hash that the step compares is the hash of the text of the procedure only. A function or a view that the
procedure calls is not in it, and the agents' principal holds db_ddladmin, so it could change that object and
the change would run with the procedure. The contract is that it calls no object of the copy and none of master.
A row of sys.sql_expression_dependencies is refused in four cases (#93 N1):
  1. it names a server (a four-part name),
  2. it names a database (a three-part name), whatever the database,
  3. it has no database name and its referenced_id is a user object (a two-part name of an object that exists),
  4. it has no database name and no referenced_id, and its referenced_entity_name is the name of a user object of
     the copy. A one-part name after EXECUTE (EXECUTE awl_helper;) is this row, with is_caller_dependent 1: at run
     time the call finds dbo.awl_helper through the ownership chain, and the agents' principal can change it.
The fourth case matches the name alone, in any schema, so it can refuse a procedure that has a row for a name that
only looks like an object of the copy. sp_CompareQueryVariants has two rows, for the aliases r and t of its DELETE statements, which are
no object, so a copy that holds a user object named r or t is refused (rename it). The third case reads the objects of master.
Not seen, because they have no row there: dynamic SQL in the procedure (the variants run through sys.sp_executesql with the caller's
rights) and a procedure name in a variable
(EXECUTE @name;, measured on the SQL Server 2025 that the live cases ran on: no row, #111), which run with the
login's own rights or through the ownership chain, where the approver's reading of the procedure text is the guard,
a four-part name through a linked server (no row on the
SQL Server 2025 that the live cases ran on, and check 10 of the step refuses an instance with a linked server),
and a two-part name of an object that is made after this runs.
*/
IF EXISTS
(
    SELECT
        1/0
    FROM [master].sys.sql_expression_dependencies AS d
    LEFT JOIN [master].sys.objects AS o
      ON o.object_id = d.referenced_id
    WHERE d.referencing_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')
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
            N'DENY EXECUTE TO [fix_test] CASCADE;';
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM [master].sys.database_principals AS dp
        WHERE dp.name = N'fix_test'
    )
    BEGIN
        EXECUTE [master].sys.sp_executesql
            N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';
    END;

    THROW 50006, N'sp_CompareQueryVariants in master names a user object of $(copy_db), or an object in another database or on another server, in sys.sql_expression_dependencies. A change to that object would run with the procedure, and the hash covers only the procedure. A user object of the copy named r or t has the name of an alias of the procedure and is refused too: rename it and run this again.', 1;
END;
GO

/*
Deny first, grant last (#111). From here the script changes things, so EXECUTE on the procedure is denied to fix_test before any of
them, when the user exists: in the copy, a database-level DENY (the guarantee against a local object named dbo.sp_CompareQueryVariants,
see step 1), and in master, a DENY on the procedure. A stop anywhere before the GRANT in the last batch (a password that the policy
refuses, a failed EXECUTE AS, the refusal below) then leaves the step refusing every run. CASCADE is needed when the user holds the
right WITH GRANT OPTION, and a DENY to the user wins over a grant to public or to a role. The GRANT of the last batch replaces the one
in master.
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
        N'DENY EXECUTE TO [fix_test] CASCADE;';
END;

IF EXISTS
(
    SELECT
        1/0
    FROM [master].sys.database_principals AS dp
    WHERE dp.name = N'fix_test'
)
BEGIN
    EXECUTE [master].sys.sp_executesql
        N'DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;';
END;
GO

/*
CREATE SYNONYM is denied to the agents' principal in the copy, also before any grant, so that a stop later leaves it in place. The checks at
the top of the step's batch run once, before the harness, and the harness keeps the original's rows in temp tables of the session (#cqv_). The
agents' login can see those tables in tempdb while the harness runs, so a synonym that it made after the checks would read them through a
normal name and let a wrong variant match. A DENY to a role reaches its members, also a member that is added later, and a REVOKE by the
agents changes nothing. The synonyms that the agents made before this runs are refused by the checks of the batch (no_temp_synonym, no_other_deny). The proof of the
agents' logins below stops the install with error 50011 when a login still holds CREATE SYNONYM in the copy (a sysadmin passes every DENY).
A rerun denies it again, which changes nothing.
The same batch denies CREATE SCHEMA and ALTER ANY DATABASE DDL TRIGGER to the agents' principal, and the same proof reads both (#391). The agents'
principal holds db_ddladmin, which holds both. With CREATE SCHEMA the agents' login makes a schema that it owns, makes a table there, moves the
storage of a table of the snapshot into it with ALTER TABLE ... SWITCH, changes the rows with the owner's rights and moves the storage back: the
hobt_id and the row count read as before. Without it, the only tables that the agents own are in schemas that they do not make. A database DDL
trigger that they made would fire on the GRANT and DENY statements that this script runs as the admin, with the admin's rights. The proof of
the owners of schemas and objects below covers what was made before the DENY.
*/
DECLARE
    @deny_synonym nvarchar(max) = N'DENY CREATE SYNONYM TO ' + QUOTENAME(N'$(agents_principal)') + N';';

EXECUTE [$(copy_db)].sys.sp_executesql
    @deny_synonym;

DECLARE
    @deny_schema nvarchar(max) = N'DENY CREATE SCHEMA TO ' + QUOTENAME(N'$(agents_principal)') + N';';

EXECUTE [$(copy_db)].sys.sp_executesql
    @deny_schema;

DECLARE
    @deny_trigger nvarchar(max) = N'DENY ALTER ANY DATABASE DDL TRIGGER TO ' + QUOTENAME(N'$(agents_principal)') + N';';

EXECUTE [$(copy_db)].sys.sp_executesql
    @deny_trigger;
GO

/*
The early, readable stop for a local object of the name that the step calls. A procedure, a procedure that was renamed to it, or a
synonym that the agents' principal made (db_ddladmin allows each) would be found in the copy before the procedure of master. The
DENY above is what keeps fix_test from running it, whenever it is made, so this is not the guarantee: an object made after this
batch is stopped by the DENY, and by the step's own proof that the DENY is there.
*/
IF OBJECT_ID(N'[$(copy_db)].dbo.sp_CompareQueryVariants') IS NOT NULL
BEGIN
    THROW 50010, N'$(copy_db) has an object named dbo.sp_CompareQueryVariants, which the step would find before the procedure of master. Drop it and run this again.', 1;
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
The user and the read role in the copy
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
refusal) would leave the step able to run a local object of the name of the procedure. The DENY comes before anything else of the user is set up,
and it stays: nothing grants EXECUTE in the copy (#137).
*/
DENY EXECUTE TO [fix_test] CASCADE;
GO

ALTER ROLE db_datareader ADD MEMBER [fix_test];

/*
fix_test reads the catalog of the copy to compare it with the snapshot (#391). db_datareader shows it the tables and the views but not the
user types, the XML schema collections, the sequences, the procedures and the functions, nor the definition of a module. VIEW DEFINITION
on the database is metadata only. A DENY VIEW DEFINITION by the agents on a schema of their own wins over it, and the step refuses that
DENY (no_other_deny).
*/
GRANT VIEW DEFINITION TO [fix_test];
GO

/*
The user in master. fix_test reads the definition of the procedure, so that the step can check it, and it cannot alter it. It runs the
procedure only after the last batch of this script, which grants EXECUTE (#111). It gets no other right in master. A user made now is a
member of public, so the DENY of EXECUTE comes first here too.
*/
EXECUTE [master].sys.sp_executesql
    N'
IF USER_ID(N''fix_test'') IS NULL
BEGIN
    CREATE USER [fix_test] FOR LOGIN [fix_test];
END;
ELSE
BEGIN
    ALTER USER [fix_test] WITH LOGIN = [fix_test];
END;

DENY EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test] CASCADE;
GRANT VIEW DEFINITION ON dbo.sp_CompareQueryVariants TO [fix_test];
DENY ALTER ON dbo.sp_CompareQueryVariants TO [fix_test];
';
GO

/*
The snapshot table (#391), next to the procedure in master. It is keyed by the name of the copy and its create_date. A row is one item of the
catalog of the copy: its kind, schema, name and type, the object_id and create_date when it has them, and a value (the column list as text,
the hash of the module, the row count, the name and the value hash of an extended property, and so on). Only the user of fix_test in master
gets SELECT. The agents' logins reach master as guest and get no right on it, which the proof after the DENY of the agents' logins reads.
This script writes it, as the login that runs it.
*/
EXECUTE [master].sys.sp_executesql
    N'
IF OBJECT_ID(N''dbo.fix_test_copy_catalog'', N''U'') IS NULL
BEGIN
    CREATE TABLE
        dbo.fix_test_copy_catalog
    (
        copy_name sysname NOT NULL,
        copy_create_date datetime NOT NULL,
        kind varchar(30) NOT NULL,
        schema_name sysname NOT NULL,
        object_name sysname NOT NULL,
        object_type nvarchar(60) NOT NULL,
        object_id integer NULL,
        create_date datetime NULL,
        value nvarchar(max) NULL
    );

    CREATE CLUSTERED INDEX
        c
    ON dbo.fix_test_copy_catalog
        (copy_name, copy_create_date, kind, schema_name, object_name);
END;

GRANT SELECT ON dbo.fix_test_copy_catalog TO [fix_test];
';
GO

/*
The agents' principal is a user or a role of the copy only. Its login reaches master as guest, so a DENY to the principal reaches nobody in
master. The logins that map to it are found here (a user: its login by sid; a role: the logins of its members, a role in a role
included), each gets a user in master when it has none, and each user is denied ALTER, CONTROL and TAKE OWNERSHIP on the procedure, so that
the agents cannot replace the text that the hash names. A DENY holds after a later grant, and a sysadmin passes it: the proof after this
batch refuses a login that it does not hold for. A user of the copy with no login cannot connect to master and is not listed.
A login that is added to the principal later is not covered until this runs again.
*/
CREATE TABLE
    #fix_test_agents
(
    id integer IDENTITY(1, 1) NOT NULL,
    login_name sysname NOT NULL,
    login_sid varbinary(85) NOT NULL,
    master_user sysname NULL,
    alter_right integer NULL,
    control_right integer NULL,
    take_ownership_right integer NULL
);

WITH
    members
(
    principal_id,
    type,
    sid
)
AS
(
    SELECT
        dp.principal_id,
        dp.type,
        dp.sid
    FROM [$(copy_db)].sys.database_principals AS dp
    WHERE dp.name = N'$(agents_principal)'

    UNION ALL

    SELECT
        m.principal_id,
        m.type,
        m.sid
    FROM members AS x
    JOIN [$(copy_db)].sys.database_role_members AS drm
      ON drm.role_principal_id = x.principal_id
    JOIN [$(copy_db)].sys.database_principals AS m
      ON m.principal_id = drm.member_principal_id
    WHERE x.type = 'R'
)
INSERT
    #fix_test_agents
(
    login_name,
    login_sid
)
SELECT DISTINCT
    sp.name,
    sp.sid
FROM members AS mm
JOIN sys.server_principals AS sp
  ON sp.sid = mm.sid
WHERE mm.type <> 'R'
AND   sp.type IN ('S', 'U', 'G');

UPDATE
    a
SET
    a.master_user =
    (
        SELECT TOP (1)
            mp.name
        FROM [master].sys.database_principals AS mp
        WHERE mp.sid = a.login_sid
        AND   mp.type IN ('S', 'U', 'G')
    )
FROM #fix_test_agents AS a;

DECLARE
    @i integer = 1,
    @max integer = (SELECT MAX(a.id) FROM #fix_test_agents AS a),
    @login sysname,
    @user sysname,
    @sql nvarchar(max);

WHILE @i <= @max
BEGIN
    SELECT
        @login = a.login_name,
        @user = a.master_user
    FROM #fix_test_agents AS a
    WHERE a.id = @i;

    IF @user IS NULL
    BEGIN
        SELECT
            @user = @login,
            @sql = N'CREATE USER ' + QUOTENAME(@login) + N' FOR LOGIN ' + QUOTENAME(@login) + N';';

        EXECUTE [master].sys.sp_executesql
            @sql;

        UPDATE
            a
        SET
            a.master_user = @user
        FROM #fix_test_agents AS a
        WHERE a.id = @i;
    END;

    SELECT
        @sql = N'DENY ALTER ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'
             + N'DENY CONTROL ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';'
             + N'DENY TAKE OWNERSHIP ON dbo.sp_CompareQueryVariants TO ' + QUOTENAME(@user) + N';';

    EXECUTE [master].sys.sp_executesql
        @sql;

    SELECT
        @i += 1;
END;
GO

/*
The proof: each of those logins asks for its own rights on the procedure in master, as itself. Any 1, or no answer, stops the install with
error 50011 before the GRANT of the last batch: a login that is a sysadmin, or one whose rights come in a way that a DENY to its
user does not reach. A DENY on the procedure lowers the three rights on it to 0 even for a member of db_owner of master, so the login
also reads CONTROL on master itself, which a DENY on the procedure does not touch and which db_owner and sysadmin hold. The batches since the
USE above run in the copy, so the read of CREATE SYNONYM names no database and answers for the copy: it is 1 for a login that the DENY of
CREATE SYNONYM above does not reach (a sysadmin, or the owner of the copy). CREATE SCHEMA and ALTER ANY DATABASE DDL TRIGGER are read the same way: they are
denied above because db_ddladmin holds both, and a login that the DENY does not reach stops the install here too.
*/
DECLARE
    @i integer = 1,
    @max integer = (SELECT MAX(a.id) FROM #fix_test_agents AS a),
    @login sysname,
    @alter integer,
    @control integer,
    @take integer,
    @master_control integer,
    @synonym integer,
    @schema integer,
    @trigger integer,
    @message nvarchar(2048);

WHILE @i <= @max
BEGIN
    SELECT
        @login = a.login_name
    FROM #fix_test_agents AS a
    WHERE a.id = @i;

    EXECUTE AS LOGIN = @login;

    SELECT
        @alter = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'ALTER'), 1),
        @control = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'CONTROL'), 1),
        @take = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.sp_CompareQueryVariants', N'OBJECT', N'TAKE OWNERSHIP'), 1),
        @master_control = ISNULL(HAS_PERMS_BY_NAME(N'master', N'DATABASE', N'CONTROL'), 1),
        @synonym = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SYNONYM'), 1),
        @schema = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'CREATE SCHEMA'), 1),
        @trigger = ISNULL(HAS_PERMS_BY_NAME(NULL, N'DATABASE', N'ALTER ANY DATABASE DDL TRIGGER'), 1);

    REVERT;

    UPDATE
        a
    SET
        a.alter_right = @alter,
        a.control_right = @control,
        a.take_ownership_right = @take
    FROM #fix_test_agents AS a
    WHERE a.id = @i;

    IF @alter + @control + @take + @master_control + @synonym + @schema + @trigger > 0
    BEGIN
        SELECT
            @message = N'The login ' + @login + N', which maps to $(agents_principal), holds a right that the DENY does not remove (on sp_CompareQueryVariants in master: ALTER '
                     + CONVERT(nvarchar(1), @alter) + N', CONTROL ' + CONVERT(nvarchar(1), @control) + N', TAKE OWNERSHIP ' + CONVERT(nvarchar(1), @take)
                     + N', CONTROL on master ' + CONVERT(nvarchar(1), @master_control) + N'; in $(copy_db): CREATE SYNONYM ' + CONVERT(nvarchar(1), @synonym)
                     + N', CREATE SCHEMA ' + CONVERT(nvarchar(1), @schema) + N', ALTER ANY DATABASE DDL TRIGGER ' + CONVERT(nvarchar(1), @trigger)
                     + N'). It could replace the procedure, make a synonym for a table of the harness, make a schema and change rows by a SWITCH, or make a database DDL trigger. Take the right from that login (a sysadmin passes every DENY) and run this again.';

        THROW 50011, @message, 1;
    END;

    SELECT
        @i += 1;
END;

SELECT
    agents_login = a.login_name,
    user_in_master = a.master_user,
    alter_right = a.alter_right,
    control_right = a.control_right,
    take_ownership_right = a.take_ownership_right
FROM #fix_test_agents AS a
ORDER BY
    a.id;
GO

/*
The proof for the snapshot table (#391): each of those logins asks for its own rights on master.dbo.fix_test_copy_catalog, as itself. Any 1, or
no answer, stops the install with error 50012 before the snapshot and the GRANT of the last batch: a login that is a sysadmin or an owner of
master, or one that holds a right on the table in a way that the table's own grants do not show. Whoever can write the table can write the
baseline that the step compares the copy with.
*/
DECLARE
    @i integer = 1,
    @max integer = (SELECT MAX(a.id) FROM #fix_test_agents AS a),
    @login sysname,
    @insert integer,
    @update integer,
    @delete integer,
    @alter integer,
    @control integer,
    @message nvarchar(2048);

WHILE @i <= @max
BEGIN
    SELECT
        @login = a.login_name
    FROM #fix_test_agents AS a
    WHERE a.id = @i;

    EXECUTE AS LOGIN = @login;

    SELECT
        @insert = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'INSERT'), 1),
        @update = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'UPDATE'), 1),
        @delete = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'DELETE'), 1),
        @alter = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'ALTER'), 1),
        @control = ISNULL(HAS_PERMS_BY_NAME(N'master.dbo.fix_test_copy_catalog', N'OBJECT', N'CONTROL'), 1);

    REVERT;

    IF @insert + @update + @delete + @alter + @control > 0
    BEGIN
        SELECT
            @message = N'The login ' + @login + N', which maps to $(agents_principal), holds a right on master.dbo.fix_test_copy_catalog (INSERT '
                     + CONVERT(nvarchar(1), @insert) + N', UPDATE ' + CONVERT(nvarchar(1), @update) + N', DELETE ' + CONVERT(nvarchar(1), @delete)
                     + N', ALTER ' + CONVERT(nvarchar(1), @alter) + N', CONTROL ' + CONVERT(nvarchar(1), @control)
                     + N'). It could write the baseline that the step compares the copy with. Take the right from that login (a sysadmin passes every DENY) and run this again.';

        THROW 50012, @message, 1;
    END;

    SELECT
        @i += 1;
END;
GO

/*
The proof of the owners (#391): the copy has no schema and no object that the agents' principal, or a role that it is a member of other than a
fixed database role, owns, and stops the install with error 50013 and what it found when it has. The DENY of CREATE SCHEMA keeps the agents from
making a schema, but a schema that they made before it, or that an admin gave them, still works: the owner of a schema and of a table can
move the storage of a table of the snapshot into its own table with ALTER TABLE ... SWITCH, change the rows there with the owner's rights,
and move it back, and the hobt_id and the row count read as before. A table made by the agents in a schema that they do not own is owned by
that schema's owner, so only an object with an owner of its own (sys.objects.principal_id is not NULL) is read. The members of a role that the
principal is, and the roles that it is a member of, are read with it. Drop the schema or the object, or give it to dbo, and run this again.
*/
CREATE TABLE
    #fix_test_owners
(
    principal_id integer NOT NULL PRIMARY KEY
);

WITH
    members
(
    principal_id,
    type
)
AS
(
    SELECT
        dp.principal_id,
        dp.type
    FROM [$(copy_db)].sys.database_principals AS dp
    WHERE dp.name = N'$(agents_principal)'

    UNION ALL

    SELECT
        m.principal_id,
        m.type
    FROM members AS x
    JOIN [$(copy_db)].sys.database_role_members AS drm
      ON drm.role_principal_id = x.principal_id
    JOIN [$(copy_db)].sys.database_principals AS m
      ON m.principal_id = drm.member_principal_id
    WHERE x.type = 'R'
)
INSERT
    #fix_test_owners
(
    principal_id
)
SELECT DISTINCT
    mm.principal_id
FROM members AS mm;

WITH
    roles
(
    principal_id
)
AS
(
    SELECT
        dp.principal_id
    FROM [$(copy_db)].sys.database_principals AS dp
    WHERE dp.name = N'$(agents_principal)'

    UNION ALL

    SELECT
        r.principal_id
    FROM roles AS x
    JOIN [$(copy_db)].sys.database_role_members AS drm
      ON drm.member_principal_id = x.principal_id
    JOIN [$(copy_db)].sys.database_principals AS r
      ON r.principal_id = drm.role_principal_id
    WHERE r.is_fixed_role = 0
    AND   r.name <> N'public'
)
INSERT
    #fix_test_owners
(
    principal_id
)
SELECT DISTINCT
    rr.principal_id
FROM roles AS rr
WHERE NOT EXISTS
(
    SELECT
        1/0
    FROM #fix_test_owners AS o
    WHERE o.principal_id = rr.principal_id
);

DECLARE
    @schemas nvarchar(max),
    @objects nvarchar(max),
    @message nvarchar(2048);

SELECT
    @schemas = STRING_AGG(CONVERT(nvarchar(max), s.name + N' (owner ' + dp.name + N')'), N', ')
FROM [$(copy_db)].sys.schemas AS s
JOIN [$(copy_db)].sys.database_principals AS dp
  ON dp.principal_id = s.principal_id
WHERE EXISTS
(
    SELECT
        1/0
    FROM #fix_test_owners AS o
    WHERE o.principal_id = s.principal_id
);

SELECT
    @objects = STRING_AGG(CONVERT(nvarchar(max), SCHEMA_NAME(ob.schema_id) + N'.' + ob.name + N' (owner ' + dp.name + N')'), N', ')
FROM [$(copy_db)].sys.objects AS ob
JOIN [$(copy_db)].sys.database_principals AS dp
  ON dp.principal_id = ob.principal_id
WHERE ob.principal_id IS NOT NULL
AND   EXISTS
(
    SELECT
        1/0
    FROM #fix_test_owners AS o
    WHERE o.principal_id = ob.principal_id
);

IF @schemas IS NOT NULL
OR @objects IS NOT NULL
BEGIN
    SELECT
        @message = N'$(copy_db) holds a schema or an object that $(agents_principal), or a role that it belongs to, owns. Schemas: '
                 + ISNULL(LEFT(@schemas, 600), N'none') + N'. Objects: ' + ISNULL(LEFT(@objects, 600), N'none')
                 + N'. The owner of a table can SWITCH the storage of a table of the snapshot into it, change the rows and switch it back, with the same hobt_id and row count. Drop it, or give it to dbo, and run this again.';

    THROW 50013, @message, 1;
END;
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
    HAS_PERMS_BY_NAME(a.full_name, N'OBJECT', N'EXECUTE') = 1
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
The trigger that refuses every SWITCH (#391, round 2, the twin in dbo). The agents hold ALTER on the tables of dbo, so they make an empty twin of a table of the
snapshot with SELECT INTO, move the storage of the table into it with ALTER TABLE ... SWITCH, rewrite the columns there with DDL alone (ADD a column with a default
and DROP the default, DROP COLUMN, sp_rename of the new one), move the storage back and drop the twin: the values of the table changed with no write of a row, and its
object_id, create_date, hobt_id and row count read as before. A database DDL trigger FOR ALTER_TABLE reads the text of the command (the CommandText element of EVENTDATA, cut out as a string: the XML method value() needs
QUOTED_IDENTIFIER ON, which the session of sqlcmd does not have, and the trigger keeps the setting of the session that makes it) and, when it holds the word
SWITCH in any letter case (CHARINDEX with the case-insensitive collation of the Latin1_General_100 family, so that the collation of the copy does not matter),
ends the transaction and stops with error 50014. It refuses every SWITCH of the copy, not only of a table of the snapshot, so a name that holds the word (a table
named switchboard) is refused too. The trigger is made here by the admin, so it is owned by dbo, and the agents cannot disable or drop it (ALTER ANY DATABASE DDL
TRIGGER is denied to them above and read in step 6). It comes after every check above and before the snapshot, which holds it as a row of the kind
database_ddl_trigger, so a drop, an ALTER or a DISABLE of it is refused by the compare. A rerun finds it there with the same text, which the proof of the strays checked, and enables it.
*/
DECLARE
    @no_switch nvarchar(max);

SELECT
    @no_switch = n.definition
FROM #fix_test_no_switch AS n;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM [$(copy_db)].sys.triggers AS tr
    WHERE tr.parent_class = 0
    AND   tr.name = N'fix_test_no_switch'
)
BEGIN
    EXECUTE [$(copy_db)].sys.sp_executesql @no_switch;
END;
ELSE
BEGIN
    EXECUTE [$(copy_db)].sys.sp_executesql N'ENABLE TRIGGER fix_test_no_switch ON DATABASE;';
END;
GO

/*
The snapshot of the copy (#391). It is written when master.dbo.fix_test_copy_catalog holds no row for the name of this copy and its create_date, or when
retake_snapshot is 1, and then it replaces every row of this name. It comes after every check above and before the last batch, so an install that stops
earlier leaves no snapshot for this copy and the step that compares with it refuses. A second run on the same copy does not take it again, since the changes
of the agents since the first run would pass as the baseline. A copy that is made again has a new create_date and gets a new one.
Each row is one item: the kind, the schema, the name, the type, the object_id and create_date when it has them, and a value. modify_date is not read, since an
index or a statistic changes it. The kinds are object (every user object of sys.objects), columns (the column list of a table or a view, with the hash of a
computed column), module (the hash of the definition), row_count (the rows of a heap or of a clustered index, and for a table the hobt_id of each partition of it), schema (with its owner), type, xml_schema_collection,
partition_function (with its boundary values), partition_scheme, sequence (without its current value), synonym (with its base object), extended_property and database_ddl_trigger (with is_disabled and the hash of its definition)
(the name and the hash of the value).
*/
DECLARE
    @copy_name sysname = DB_NAME(),
    @copy_create_date datetime =
    (
        SELECT
            d.create_date
        FROM sys.databases AS d
        WHERE d.database_id = DB_ID()
    ),
    @retake integer = $(retake_snapshot);

IF @retake = 1
OR NOT EXISTS
   (
       SELECT
           1/0
       FROM [master].dbo.fix_test_copy_catalog AS c
       WHERE c.copy_name = @copy_name
       AND   c.copy_create_date = @copy_create_date
   )
BEGIN
    DELETE
        c
    FROM [master].dbo.fix_test_copy_catalog AS c
    WHERE c.copy_name = @copy_name;

    INSERT
        [master].dbo.fix_test_copy_catalog
    (
        copy_name,
        copy_create_date,
        kind,
        schema_name,
        object_name,
        object_type,
        object_id,
        create_date,
        value
    )
    SELECT
        @copy_name,
        @copy_create_date,
        s.kind,
        s.schema_name,
        s.object_name,
        s.object_type,
        s.object_id,
        s.create_date,
        s.value
    FROM
    (
        SELECT
            kind = 'object',
            schema_name = SCHEMA_NAME(o.schema_id),
            object_name = o.name,
            object_type = o.type,
            object_id = o.object_id,
            create_date = o.create_date,
            value = CONVERT(nvarchar(max), NULL)
        FROM sys.objects AS o
        WHERE o.is_ms_shipped = 0

        UNION ALL

        SELECT
            'columns',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            (
                SELECT
                    STRING_AGG
                    (
                        CONVERT
                        (
                            nvarchar(max),
                            CONCAT
                            (
                                c.column_id, N':', c.name, N':', c.user_type_id, N':', c.max_length, N':', c.precision, N':', c.scale, N':',
                                c.is_nullable, N':', c.is_computed, N':', c.is_identity, N':', c.collation_name, N':',
                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)
                            )
                        ),
                        N','
                    )
                    WITHIN GROUP (ORDER BY c.column_id)
                FROM sys.columns AS c
                LEFT JOIN sys.computed_columns AS cc
                  ON  cc.object_id = c.object_id
                  AND cc.column_id = c.column_id
                WHERE c.object_id = o.object_id
            )
        FROM sys.objects AS o
        WHERE o.is_ms_shipped = 0
        AND   o.type IN ('U', 'V')

        UNION ALL

        SELECT
            'module',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)
        FROM sys.sql_modules AS m
        JOIN sys.objects AS o
          ON o.object_id = m.object_id
        WHERE o.is_ms_shipped = 0

        UNION ALL

        SELECT
            'row_count',
            SCHEMA_NAME(o.schema_id),
            o.name,
            o.type,
            o.object_id,
            o.create_date,
            CONCAT
            (
                CONVERT(nvarchar(30), SUM(p.rows)),
                N':' +
                STRING_AGG
                (
                    CASE
                        WHEN o.type = 'U'
                        THEN CONVERT(nvarchar(max), p.hobt_id)
                    END,
                    N','
                )
                WITHIN GROUP (ORDER BY p.partition_number)
            )
        FROM sys.objects AS o
        JOIN sys.partitions AS p
          ON  p.object_id = o.object_id
          AND p.index_id IN (0, 1)
        WHERE o.is_ms_shipped = 0
        AND   o.type IN ('U', 'V')
        GROUP BY
            o.schema_id,
            o.name,
            o.type,
            o.object_id,
            o.create_date

        UNION ALL

        SELECT
            'schema',
            sc.name,
            N'',
            N'SCHEMA',
            NULL,
            NULL,
            USER_NAME(sc.principal_id)
        FROM sys.schemas AS sc
        WHERE sc.schema_id < 16384
        AND   sc.name NOT IN (N'sys', N'INFORMATION_SCHEMA', N'guest')

        UNION ALL

        SELECT
            'type',
            SCHEMA_NAME(t.schema_id),
            t.name,
            N'TYPE',
            NULL,
            NULL,
            CONCAT(t.user_type_id, N':', t.system_type_id, N':', t.max_length, N':', t.precision, N':', t.scale, N':', t.is_nullable, N':', t.is_table_type)
        FROM sys.types AS t
        WHERE t.is_user_defined = 1

        UNION ALL

        SELECT
            'xml_schema_collection',
            SCHEMA_NAME(x.schema_id),
            x.name,
            N'XML SCHEMA COLLECTION',
            NULL,
            x.create_date,
            CONVERT(nvarchar(20), x.xml_collection_id)
        FROM sys.xml_schema_collections AS x
        WHERE x.schema_id <> SCHEMA_ID(N'sys')

        UNION ALL

        SELECT
            'partition_function',
            N'',
            pf.name,
            N'PARTITION FUNCTION',
            NULL,
            pf.create_date,
            CONCAT
            (
                pf.function_id, N':', pf.fanout, N':', pf.boundary_value_on_right, N':',
                (
                    SELECT
                        STRING_AGG(CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value)), N',') WITHIN GROUP (ORDER BY r.boundary_id)
                    FROM sys.partition_range_values AS r
                    WHERE r.function_id = pf.function_id
                )
            )
        FROM sys.partition_functions AS pf

        UNION ALL

        SELECT
            'partition_scheme',
            N'',
            ps.name,
            N'PARTITION SCHEME',
            NULL,
            NULL,
            CONCAT(ps.data_space_id, N':', ps.function_id)
        FROM sys.partition_schemes AS ps

        UNION ALL

        SELECT
            'sequence',
            SCHEMA_NAME(q.schema_id),
            q.name,
            q.type,
            q.object_id,
            q.create_date,
            CONCAT
            (
                CONVERT(nvarchar(100), q.start_value), N':', CONVERT(nvarchar(100), q.increment), N':', CONVERT(nvarchar(100), q.minimum_value), N':',
                CONVERT(nvarchar(100), q.maximum_value), N':', q.is_cycling, N':', q.user_type_id
            )
        FROM sys.sequences AS q

        UNION ALL

        SELECT
            'synonym',
            SCHEMA_NAME(sy.schema_id),
            sy.name,
            sy.type,
            sy.object_id,
            sy.create_date,
            sy.base_object_name
        FROM sys.synonyms AS sy

        UNION ALL

        SELECT
            'extended_property',
            ISNULL(CASE e.class WHEN 1 THEN OBJECT_SCHEMA_NAME(e.major_id) WHEN 3 THEN SCHEMA_NAME(e.major_id) END, N''),
            CASE e.class
                WHEN 0 THEN N''
                WHEN 1 THEN ISNULL(OBJECT_NAME(e.major_id), N'') + CASE WHEN e.minor_id > 0 THEN N'.' + ISNULL(COL_NAME(e.major_id, e.minor_id), N'') ELSE N'' END
                WHEN 3 THEN N''
                ELSE CONCAT(e.major_id, N':', e.minor_id)
            END,
            e.class_desc,
            CASE e.class WHEN 1 THEN e.major_id END,
            NULL,
            CONCAT(e.name, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(4000), e.value)), 2))
        FROM sys.extended_properties AS e

        UNION ALL

        SELECT
            'database_ddl_trigger',
            N'',
            tr.name,
            tr.type,
            tr.object_id,
            tr.create_date,
            CONCAT(tr.is_disabled, N'|', CONVERT(varchar(64), HASHBYTES('SHA2_256', CONVERT(nvarchar(max), m.definition)), 2))
        FROM sys.triggers AS tr
        LEFT JOIN sys.sql_modules AS m
          ON m.object_id = tr.object_id
        WHERE tr.parent_class = 0
    ) AS s;
END;
GO

/*
The hash to put in config.harness_sha256, and the two settings that the hash does not cover (#221).
It is read from master.sys.sql_modules: OBJECT_DEFINITION of a procedure of master is NULL from the copy.
The live cases need both on: a procedure made without sqlcmd -I has QUOTED_IDENTIFIER off.
*/
SELECT
    harness_sha256 = CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2),
    quoted_identifier_on = CASE m.uses_quoted_identifier WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END,
    ansi_nulls_on = CASE m.uses_ansi_nulls WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END
FROM [master].sys.sql_modules AS m
WHERE m.object_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P');
GO

/*
What the run found, because a login or a user named fix_test that was there before is reused as it is.
The login should not be disabled and should have CHECK_POLICY on, no server role and no server permission (the third and
fourth result sets are empty). The user should be in db_datareader only.
Its other grants should be, in the copy, the CONNECT of the database, VIEW DEFINITION on the database and the database-level DENY EXECUTE, and in master (the last result set) the
CONNECT, VIEW DEFINITION on the procedure, the DENY ALTER and the DENY EXECUTE above (the GRANT of the last batch comes after this listing and
replaces that DENY), SELECT on master.dbo.fix_test_copy_catalog (not listed), and nothing else.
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
WHERE gp.name = N'fix_test';

SELECT
    grantee_in_master = gp.name,
    permission = dp.permission_name,
    state = dp.state_desc,
    class = dp.class_desc,
    object_name =
        CASE
            WHEN dp.class = 1
            THEN QUOTENAME(OBJECT_SCHEMA_NAME(dp.major_id, 1)) + N'.' + QUOTENAME(OBJECT_NAME(dp.major_id, 1))
            WHEN dp.class = 3
            THEN QUOTENAME(SCHEMA_NAME(dp.major_id))
        END
FROM [master].sys.database_permissions AS dp
JOIN [master].sys.database_principals AS gp
  ON gp.principal_id = dp.grantee_principal_id
WHERE gp.name = N'fix_test'
AND   NOT
(
    dp.class = 1
    AND dp.major_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')
    AND dp.permission_name = N'EXECUTE'
    AND dp.state IN ('G', 'W')
)
AND   NOT
(
    dp.class = 1
    AND dp.major_id = OBJECT_ID(N'master.dbo.fix_test_copy_catalog', N'U')
    AND dp.permission_name = N'SELECT'
    AND dp.state IN ('G', 'W')
);

SELECT
    user_in_master = m.name,
    role_name = r.name
FROM [master].sys.database_role_members AS drm
JOIN [master].sys.database_principals AS m
  ON m.principal_id = drm.member_principal_id
JOIN [master].sys.database_principals AS r
  ON r.principal_id = drm.role_principal_id
WHERE m.name = N'fix_test';
GO

/*
The last batch: fix_test may run the procedure only when every check above has passed (#111). It replaces the DENY of the start
of the changes, in master, with no grant option. The database-level DENY in the copy stays.
*/
EXECUTE [master].sys.sp_executesql
    N'GRANT EXECUTE ON dbo.sp_CompareQueryVariants TO [fix_test];';
GO
