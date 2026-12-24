/*
Install the login that fix-test runs as.

Run it as a login that can create logins and users, read password hashes and change rights in master and in the copy (a sysadmin), on the instance that holds the copy:

    set fix_test_password=<a password you generated, with no single quote and no dollar sign>
    sqlcmd -S <your test instance> -E -b -i components/fix-test/install.sql -v copy_db=<the copy> agents_principal=<user or role> control_db=<the twin> retake_snapshot=0

The password is a sqlcmd variable. Pass it in the environment, as above, and not with -v, so
that it is never on a command line. agents_principal is the database user or role in the copy
that the agents' own login works as. It is the principal that must not be able to change the
procedure. control_db is the name of the twin: a database that this script makes from the copy (step 12), with no default, like retake_snapshot: the admin sets it with
-v control_db=<name> on the command line (the name is not a secret). It must name a database that does not exist, or one that this script made as the twin of
the same copy.

The procedure is sp_CompareQueryVariants of the DarlingData repository, installed in master with sqlcmd -I (QUOTED_IDENTIFIER and
ANSI_NULLS on). The step calls it as dbo.sp_CompareQueryVariants from the copy: SQL Server finds a procedure named sp_ in master from any
database and runs it in the context of the caller, so the variants run in the copy. It has no database parameter, so a three-part call
would run them in master.

What it does:
    1. Refuses to run unless the copy has the extended property agent_workflows_copy, with the
       value <this instance>/<the copy> that the README gives, and agents_principal exists in
       the copy, and master.dbo.sp_CompareQueryVariants is installed with QUOTED_IDENTIFIER and ANSI_NULLS on, and it
       names no server, no database (any database name, except the row of an XML method call, see the check below) and no user object (by a
       one-part or a two-part name) in sys.sql_expression_dependencies. The hash of the procedure
       covers only its own text, so an object that it calls could be changed and
       would run through the ownership chain. The procedure has rows there for aliases of its UPDATE and DELETE statements, with no object
       behind them. The fourth case of the check below matches such a name against the user objects of the copy, so a copy that holds a user
       object with the name of such an alias is refused, and the message names the object.
       Deny first, grant last (#111): when the copy has the user fix_test, a database-level DENY EXECUTE to it in the copy and a DENY
       EXECUTE on the procedure to its user in master come before anything else is changed, and also in the refusal of step 1 for
       a procedure that names an object (the stop with error 50015 below makes the one in master only, #427), and again at the end of the batch that makes the user (a user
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
       The message names each trigger and says to read and remove it, then run the install again. This stop changes nothing in the copy. In master it denies
       EXECUTE on the procedure to fix_test when that user exists, so the step refuses every run until an install finishes (#427).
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
       every run until an install that finishes grants it. In the same way it then stops with error 50019 when the copy has a DENY for fix_test,
       for public or for a role of fix_test, other than the database-level DENY EXECUTE of step 1, because the step refuses every run on such a
       copy (check 16, no_other_deny). The message names each DENY: revoke it and run this again. Step 12 reads the twin in the same way.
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

   12. Makes the twin (#395): a second database named control_db, from a COPY_ONLY backup of the copy and a RESTORE (WITH REPLACE only over a twin of its own), at the first
       install and at each run with retake_snapshot=1; the backup file is deleted after the restore. A database of that name that this script did not make (it has no
       extended property fix_test_control_twin with the value <this instance>/<the copy>) stops the run with error 50016 before any RESTORE. A copy with a file that is not
       a data or a log file, or an instance whose backup path cannot be read, stops it with error 50017. It drops the agents' principal and every member of it from the twin,
       and the roles that they own, and makes fix_test a user of the twin with db_datareader, VIEW DEFINITION and the database DENY EXECUTE only. It changes the integer
       and the date and time columns of the user tables of the twin by a keyed permutation (the comment before the batch of the change says which columns are left out, and
       the run prints them; an identity column is changed by deleting the rows of its table and inserting them again under IDENTITY_INSERT, so the table is kept with its IDENTITY
       property, its indexes and its views, and the twin holds the indexes of the copy as of the last install or retake, for every table), writes the snapshot of the twin like that of the copy, and then reads, as each agents' login, that it has no access to the twin
       (HAS_DBACCESS and a try of USE), and stops with error 50018 when it has. The round keys of the permutations are drawn with CRYPT_GEN_RANDOM into a temp table of this
       session and dropped at the end.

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
before the first install. Before it stops, it denies EXECUTE on the procedure to the user fix_test in master, and it changes nothing in the copy (#427).
A rerun over the trigger of an earlier install passes. The text of the trigger is kept here once, in the temp table #fix_test_no_switch,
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
    @found_cut integer,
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
    /*
    A rerun that stops here must not leave the EXECUTE of an earlier install with fix_test (#427). The DENY is in master only: a DENY in the copy
    could fire the trigger that this stop is about. The check of error 50003 above has proved that the procedure is there.
    */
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

    /*
    THROW reads a % in its text as a format mark, and one % of a name would blank the whole message, so each % is doubled and comes back as one
    (#423). This holds for each THROW below whose @message carries a name. The doubling comes after the cut, so it never leaves half a pair. A list
    is cut shorter by one character for each % in it, so the doubled list stays inside its limit, and the limits keep the whole message under the
    2048 characters of @message also when each name is 128 percent signs.
    */
    SELECT
        @found_cut = 1200 - LEN(REPLACE(LEFT(@found, 1200) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@found, 1200));

    SELECT
        @message =
            REPLACE
            (
                (
                      N'$(copy_db) holds a database DDL trigger that this script did not make: ' + LEFT(@found, @found_cut)
                    + N'. It would fire on each statement that this script runs in the copy, with the rights of the admin who runs it. Read it and remove it (DROP TRIGGER <name> ON DATABASE, or put back the text that this script makes for fix_test_no_switch), then run the install again. The copy was not changed. If fix_test has a user in master, EXECUTE on sp_CompareQueryVariants is now denied to it, and the next install that finishes gives it back.'
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50015, @message, 1;
END;
GO

/*
The hash that the step compares is the hash of the text of the procedure only. A function or a view that the
procedure calls is not in it, and the agents' principal holds db_ddladmin, so it could change that object and
the change would run with the procedure. The contract is that it calls no object of the copy and none of master.
A row of sys.sql_expression_dependencies is refused in four cases (#93 N1):
  1. it names a server (a four-part name),
  2. it names a database (a three-part name), whatever the database, unless it is the row of <alias>.query_plan.value(...) (below),
  3. it has no database name and its referenced_id is a user object (a two-part name of an object that exists),
  4. it has no database name and no referenced_id, and its referenced_entity_name is the name of a user object of
     the copy. A one-part name after EXECUTE (EXECUTE awl_helper;) is this row, with is_caller_dependent 1: at run
     time the call finds dbo.awl_helper through the ownership chain, and the agents' principal can change it.
The fourth case matches the name alone, in any schema, so it can refuse a procedure that has a row for a name that
only looks like an object of the copy. sp_CompareQueryVariants has such rows for aliases of its UPDATE and DELETE statements, which are
no object, so a copy that holds a user object with the name of one is refused, and the message names the object (rename it). The third
case reads the objects of master. The message names the refused rows of all four cases.
The second case lets one row pass: the XML method call <alias>.query_plan.value(...), which SQL Server records as database <alias>, schema
query_plan, entity value, with no referenced_id and is_ambiguous 1. A call of a scalar function in another database gives the same row when
its statement also reads a temp table, so is_ambiguous alone is no proof. The row passes only when the schema and the entity are exactly
these two names and no database has the name of the alias, the twin that this script makes later included. A procedure that uses another
XML method or another column is refused until its name is added here. What can still pass is a call of <database>.query_plan.value() for a
database that does not exist: it fails when it runs (Msg 4121), and when the database is made later, check 9 of the step refuses a login
that can open it.
Not seen, because they have no row there: dynamic SQL in the procedure (the variants run through sys.sp_executesql with the caller's
rights) and a procedure name in a variable
(EXECUTE @name;, measured on the SQL Server 2025 that the live cases ran on: no row, #111), which run with the
login's own rights or through the ownership chain, where the approver's reading of the procedure text is the guard,
a four-part name through a linked server (no row on the
SQL Server 2025 that the live cases ran on, and check 10 of the step refuses an instance with a linked server),
and a two-part name of an object that is made after this runs.
*/
DECLARE
    @refused_rows bigint,
    @refused nvarchar(max),
    @refused_cut integer,
    @objects nvarchar(max),
    @objects_cut integer,
    @message nvarchar(2048);

SELECT
    @refused_rows = COUNT_BIG(*),
    @refused = STRING_AGG(CONVERT(nvarchar(max), r.refused_name), N', ')
FROM
(
    SELECT
        refused_name =
            CONCAT
            (
                QUOTENAME(d.referenced_server_name) + N'.',
                QUOTENAME(d.referenced_database_name) + N'.',
                CASE
                    WHEN d.referenced_schema_name <> N''
                    THEN QUOTENAME(d.referenced_schema_name) + N'.'
                    WHEN d.referenced_database_name IS NOT NULL
                    THEN N'.'
                END,
                QUOTENAME(d.referenced_entity_name)
            )
    FROM [master].sys.sql_expression_dependencies AS d
    LEFT JOIN [master].sys.objects AS o
      ON o.object_id = d.referenced_id
    WHERE d.referencing_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')
    AND
    (
        d.referenced_server_name IS NOT NULL
        OR
        (
            d.referenced_database_name IS NOT NULL
            AND
            (
                d.is_ambiguous = 0
                OR d.referenced_id IS NOT NULL
                OR ISNULL(d.referenced_schema_name, N'') COLLATE Latin1_General_100_BIN2 <> N'query_plan'
                OR d.referenced_entity_name COLLATE Latin1_General_100_BIN2 <> N'value'
                OR DB_ID(d.referenced_database_name) IS NOT NULL
                OR d.referenced_database_name = N'$(control_db)'
            )
        )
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
) AS r;

IF @refused_rows > 0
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

    SELECT
        @objects = STRING_AGG(CONVERT(nvarchar(max), QUOTENAME(s.name) + N'.' + QUOTENAME(u.name)), N', ')
    FROM [$(copy_db)].sys.objects AS u
    JOIN [$(copy_db)].sys.schemas AS s
      ON s.schema_id = u.schema_id
    WHERE u.is_ms_shipped = 0
    AND   EXISTS
          (
              SELECT
                  1/0
              FROM [master].sys.sql_expression_dependencies AS e
              WHERE e.referencing_id = OBJECT_ID(N'master.dbo.sp_CompareQueryVariants', N'P')
              AND   e.referenced_database_name IS NULL
              AND   e.referenced_id IS NULL
              AND   e.referenced_entity_name = u.name
          );

    SELECT
        @refused_cut = 450 - LEN(REPLACE(LEFT(@refused, 450) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@refused, 450)),
        @objects_cut = 450 - LEN(REPLACE(LEFT(@objects, 450) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@objects, 450));

    SELECT
        @message =
            REPLACE
            (
                (
                      N'sp_CompareQueryVariants in master names a user object of $(copy_db), or an object in another database or on another server, in sys.sql_expression_dependencies. A change to that object would run with the procedure, and the hash covers only the procedure. '
                    + N'Refused rows (' + CONVERT(nvarchar(20), @refused_rows) + N'): ' + LEFT(@refused, @refused_cut)
                    + CASE WHEN LEN(@refused) > @refused_cut THEN N' ... (the list is cut)' ELSE N'' END + N'. '
                    + N'A user object of the copy with the name of an alias of the procedure is refused too, and so is a database with the name of an alias in <alias>.query_plan.value(...). '
                    + ISNULL(N'User objects of $(copy_db) that the procedure names, or that have the name of an alias: ' + LEFT(@objects, @objects_cut) + N'. If the name is only an alias, rename the object and run this again.',
                             N'No user object of $(copy_db) has a name that the procedure uses in one part.')
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50006, @message, 1;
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
            @message =
                REPLACE
                (
                    (
                          N'The login ' + @login + N', which maps to $(agents_principal), holds a right that the DENY does not remove (on sp_CompareQueryVariants in master: ALTER '
                        + CONVERT(nvarchar(1), @alter) + N', CONTROL ' + CONVERT(nvarchar(1), @control) + N', TAKE OWNERSHIP ' + CONVERT(nvarchar(1), @take)
                        + N', CONTROL on master ' + CONVERT(nvarchar(1), @master_control) + N'; in $(copy_db): CREATE SYNONYM ' + CONVERT(nvarchar(1), @synonym)
                        + N', CREATE SCHEMA ' + CONVERT(nvarchar(1), @schema) + N', ALTER ANY DATABASE DDL TRIGGER ' + CONVERT(nvarchar(1), @trigger)
                        + N'). It could replace the procedure, make a synonym for a table of the harness, make a schema and change rows by a SWITCH, or make a database DDL trigger. Take the right from that login (a sysadmin passes every DENY) and run this again.'
                    ) COLLATE Latin1_General_100_BIN2,
                    N'%',
                    N'%%'
                );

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
            @message =
                REPLACE
                (
                    (
                          N'The login ' + @login + N', which maps to $(agents_principal), holds a right on master.dbo.fix_test_copy_catalog (INSERT '
                        + CONVERT(nvarchar(1), @insert) + N', UPDATE ' + CONVERT(nvarchar(1), @update) + N', DELETE ' + CONVERT(nvarchar(1), @delete)
                        + N', ALTER ' + CONVERT(nvarchar(1), @alter) + N', CONTROL ' + CONVERT(nvarchar(1), @control)
                        + N'). It could write the baseline that the step compares the copy with. Take the right from that login (a sysadmin passes every DENY) and run this again.'
                    ) COLLATE Latin1_General_100_BIN2,
                    N'%',
                    N'%%'
                );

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
    @schemas_cut integer,
    @objects nvarchar(max),
    @objects_cut integer,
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
        @schemas_cut = 600 - LEN(REPLACE(LEFT(@schemas, 600) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@schemas, 600)),
        @objects_cut = 600 - LEN(REPLACE(LEFT(@objects, 600) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@objects, 600));

    SELECT
        @message =
            REPLACE
            (
                (
                      N'$(copy_db) holds a schema or an object that $(agents_principal), or a role that it belongs to, owns. Schemas: '
                    + ISNULL(LEFT(@schemas, @schemas_cut), N'none') + N'. Objects: ' + ISNULL(LEFT(@objects, @objects_cut), N'none')
                    + N'. The owner of a table can SWITCH the storage of a table of the snapshot into it, change the rows and switch it back, with the same hobt_id and row count. Drop it, or give it to dbo, and run this again.'
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50013, @message, 1;
END;
GO

/*
A DENY VIEW DEFINITION hides an object from sys.objects and sys.columns for fix_test, while a grant of UPDATE or EXECUTE on it
still works, and the step finds the objects that it counts in sys.objects. So an object that holds a right that changes
something and that fix_test cannot see would not be counted. The objects are listed here as the login that runs this
script, and then looked at as fix_test. An object that fix_test cannot see and has no such right on is not refused here: the next batch names
the DENY that hides it.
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
            REPLACE
            (
                (
                    N'fix_test holds a right that can change data on ' + CONVERT(nvarchar(20), @hidden)
                    + N' object(s) in $(copy_db) that it cannot see, for example ' + @hidden_name
                    + N'. A DENY VIEW DEFINITION hides an object from the step''s check, and the right on it still works. Remove the DENY or the right and run this again.'
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50007, @message, 1;
END;
GO

/*
The step refuses every run while the copy has a DENY for fix_test, for public or for a role of fix_test, other than the database-level DENY
EXECUTE that this script makes (check 16, no_other_deny), and it reads the twin with the same check. So the install stops here with error 50019 and
names each one, with a user, a role or an application role written as REVOKE takes it (USER::, ROLE::,
APPLICATION ROLE::). The condition is the one of the step. The step also refuses a DENY to a principal that fix_test cannot name: only another DENY to
fix_test or to public can hide a principal from it, since it holds VIEW DEFINITION on the database, and that one is found here.
This comes after the check of the hidden objects, which names the right that makes such a DENY a danger. EXECUTE on the procedure is still denied,
as at every other stop. The text of the read is kept in the temp table #fix_test_denies, and the batch after the users of the twin runs it there.
*/
DECLARE
    @denies nvarchar(max),
    @denies_cut integer,
    @message nvarchar(2048),
    @read_denies nvarchar(max) = N'
WITH
    grantees
(
    principal_id
)
AS
(
    SELECT
        dp.principal_id
    FROM sys.database_principals AS dp
    WHERE dp.principal_id IN (DATABASE_PRINCIPAL_ID(N''fix_test''), DATABASE_PRINCIPAL_ID(N''public''))

    UNION ALL

    SELECT
        drm.role_principal_id
    FROM grantees AS g
    JOIN sys.database_role_members AS drm
      ON drm.member_principal_id = g.principal_id
)
SELECT
    @denies =
        STRING_AGG
        (
            CONVERT
            (
                nvarchar(max),
                N''DENY '' + pe.permission_name COLLATE DATABASE_DEFAULT
                + CASE
                      WHEN pe.class = 0
                      THEN N''''
                      WHEN pe.class = 1
                      AND  OBJECT_NAME(pe.major_id) IS NOT NULL
                      THEN N'' ON OBJECT::'' + QUOTENAME(OBJECT_SCHEMA_NAME(pe.major_id)) + N''.'' + QUOTENAME(OBJECT_NAME(pe.major_id))
                           + ISNULL(N'' ('' + QUOTENAME(COL_NAME(pe.major_id, NULLIF(pe.minor_id, 0))) + N'')'', N'''')
                      WHEN pe.class = 3
                      THEN N'' ON SCHEMA::'' + QUOTENAME(SCHEMA_NAME(pe.major_id))
                      WHEN pe.class = 4
                      AND  mp.type IN (N''S'', N''U'', N''E'', N''C'', N''K'', N''G'', N''X'', N''R'', N''A'')
                      THEN N'' ON '' + CASE mp.type WHEN N''R'' THEN N''ROLE'' WHEN N''A'' THEN N''APPLICATION ROLE'' ELSE N''USER'' END
                           + N''::'' + QUOTENAME(mp.name COLLATE DATABASE_DEFAULT)
                      ELSE N'' ON '' + pe.class_desc COLLATE DATABASE_DEFAULT + N'' '' + CONVERT(nvarchar(11), pe.major_id)
                  END
                + N'' TO '' + QUOTENAME(USER_NAME(pe.grantee_principal_id))
            ),
            N'', ''
        )
FROM sys.database_permissions AS pe
LEFT JOIN sys.database_principals AS mp
  ON  mp.principal_id = pe.major_id
  AND pe.class = 4
WHERE pe.state = ''D''
AND   NOT
      (
          pe.class = 0
          AND pe.permission_name = N''EXECUTE''
          AND pe.grantee_principal_id = DATABASE_PRINCIPAL_ID(N''fix_test'')
      )
AND   EXISTS
      (
          SELECT
              1/0
          FROM grantees AS g
          WHERE g.principal_id = pe.grantee_principal_id
      );';

CREATE TABLE
    #fix_test_denies
(
    read_denies nvarchar(max) NOT NULL
);

INSERT INTO
    #fix_test_denies
(
    read_denies
)
VALUES
(
    @read_denies
);

EXECUTE [$(copy_db)].sys.sp_executesql
    @read_denies,
    N'@denies nvarchar(max) OUTPUT',
    @denies = @denies OUTPUT;

IF @denies IS NOT NULL
BEGIN
    SELECT
        @denies_cut = 1300 - LEN(REPLACE(LEFT(@denies, 1300) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@denies, 1300));

    SELECT
        @message =
            REPLACE
            (
                (
                      N'$(copy_db) has a DENY for fix_test, for public or for a role of fix_test that this script did not make, and the step refuses every run while it is there (no_other_deny): '
                    + LEFT(@denies, @denies_cut) + N'. Each one has to be revoked in $(copy_db). Then run this again.'
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50019, @message, 1;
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
SET QUOTED_IDENTIFIER ON;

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
            STUFF
            (
                (
                    SELECT
                        N',' +
                        CONVERT
                        (
                            nvarchar(max),
                            CONCAT
                            (
                                c.column_id, N':', c.name, N':', c.user_type_id, N':', c.max_length, N':', c.precision, N':', c.scale, N':',
                                c.is_nullable, N':', c.is_computed, N':', c.is_identity, N':', c.collation_name, N':',
                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)
                            )
                        )
                    FROM sys.columns AS c
                    LEFT JOIN sys.computed_columns AS cc
                      ON  cc.object_id = c.object_id
                      AND cc.column_id = c.column_id
                    WHERE c.object_id = o.object_id
                    ORDER BY
                        c.column_id
                    FOR XML PATH(N''), TYPE
                ).value(N'./text()[1]', N'nvarchar(max)'),
                1,
                1,
                N''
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
                STUFF
                (
                    (
                        SELECT
                            N',' +
                            CASE
                                WHEN o.type = 'U'
                                THEN CONVERT(nvarchar(max), pt.hobt_id)
                            END
                        FROM sys.partitions AS pt
                        WHERE pt.object_id = o.object_id
                        AND   pt.index_id IN (0, 1)
                        ORDER BY
                            pt.partition_number
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
                )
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
                STUFF
                (
                    (
                        SELECT
                            N',' + CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value))
                        FROM sys.partition_range_values AS r
                        WHERE r.function_id = pf.function_id
                        ORDER BY
                            r.boundary_id
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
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
The twin (#395). The twin is a second database, control_db, made from the copy as the snapshot above holds it, with the integer and the date and
time columns of its user tables changed by a keyed permutation. A second run of the compare on it shows that a variant reads the data and does
not type or compute the rows of the original (the second part of #395, in the step). It is made at the first install and again at each run with
retake_snapshot=1, and a rerun with retake_snapshot=0 over a twin that this script made leaves it as it is. The twin is the same size as the copy.
The build prints one line for each of its stages, in the form 'Twin build: <stage> <n> ms' (the time since the line before it), and at the end the total and the size of the
log file of the twin and its used space in MB, so that a run on a large copy shows which stage costs the most. No key and no key-derived value is in a printed line.
The batches of the twin come after the snapshot of the copy, so a twin is always made from a copy that has its snapshot.

The first batch refuses a stranger: a database of the name of the twin that does not hold the extended property fix_test_control_twin with the
value <this instance>/<the copy> (set by this script on a twin that it made) is not touched, because RESTORE ... WITH REPLACE over it would destroy
it (error 50016, before any RESTORE). The temp tables of the twin (#ctl_state, #ctl_cols, #ctl_groups, #ctl_keys, #ctl_w, #ctl_walk, #ctl_map, #ctl_tabs, #ctl_pairs, #ctl_fkdef and #ctl_trg) are made
here and live to the end of the session. #ctl_keys holds the round keys of the permutations: they come from CRYPT_GEN_RANDOM in this session
and are never in a literal, a parameter of sp_executesql or a statement with OPTION (RECOMPILE), because a cached plan keeps the values of its
parameters and the agents' login can hold VIEW SERVER STATE. Each statement of the change reads them from the temp table at run time.
*/
IF DB_ID(N'$(control_db)') IS NOT NULL
BEGIN
    DECLARE
        @twin_marker nvarchar(4000) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME(DB_ID(N'$(copy_db)')),
        @twin_found integer = 0;

    EXECUTE [$(control_db)].sys.sp_executesql
        N'SELECT @n = COUNT_BIG(*) FROM sys.extended_properties AS ep WHERE ep.class = 0 AND ep.name = N''fix_test_control_twin'' AND CONVERT(nvarchar(4000), ep.value) COLLATE Latin1_General_100_BIN2 = @m;',
        N'@n integer OUTPUT, @m nvarchar(4000)',
        @n = @twin_found OUTPUT,
        @m = @twin_marker;

    IF @twin_found = 0
    BEGIN
        THROW 50016, N'A database named $(control_db) exists and this script did not make it as the twin of $(copy_db) (it has no extended property fix_test_control_twin with the value <this instance>/<the copy>). RESTORE ... WITH REPLACE over it would destroy it, so the database named $(control_db) was not changed. The step stays refused until an install ends cleanly, because the DENY of this script has already run. Name another database in control_db, or drop this one if it is yours to drop, and run this again.', 1;
    END;
END;

CREATE TABLE
    #ctl_state
(
    build bit NOT NULL,
    started datetime2(3) NOT NULL,
    tick datetime2(7) NOT NULL
);

CREATE TABLE
    #ctl_cols
(
    col_id integer IDENTITY(1, 1) NOT NULL PRIMARY KEY,
    object_id integer NOT NULL,
    column_id integer NOT NULL,
    schema_name sysname NOT NULL,
    table_name sysname NOT NULL,
    column_name sysname NOT NULL,
    type_name sysname NOT NULL,
    kind char(1) NOT NULL,
    is_identity bit NOT NULL,
    group_id integer NOT NULL DEFAULT 0,
    max_value bigint NULL,
    lo date NULL,
    hi date NULL,
    left_out nvarchar(300) NULL,
    live bit NOT NULL DEFAULT 0
);

CREATE TABLE
    #ctl_groups
(
    group_id integer NOT NULL PRIMARY KEY,
    kind char(1) NOT NULL,
    span bigint NULL,
    lo date NULL,
    h integer NOT NULL DEFAULT 1,
    left_out nvarchar(300) NULL
);

CREATE TABLE
    #ctl_keys
(
    group_id integer NOT NULL PRIMARY KEY,
    k1 integer NOT NULL,
    k2 integer NOT NULL,
    k3 integer NOT NULL
);

CREATE TABLE
    #ctl_w
(
    group_id integer NOT NULL,
    old_value bigint NOT NULL,
    PRIMARY KEY CLUSTERED (group_id, old_value) WITH (IGNORE_DUP_KEY = ON)
);

CREATE TABLE
    #ctl_walk
(
    old_value bigint NOT NULL PRIMARY KEY,
    cur_value bigint NOT NULL
);

CREATE TABLE
    #ctl_map
(
    group_id integer NOT NULL,
    old_value bigint NOT NULL,
    cur_value bigint NOT NULL,
    PRIMARY KEY CLUSTERED (group_id, old_value)
);

CREATE TABLE
    #ctl_tabs
(
    object_id integer NOT NULL PRIMARY KEY,
    schema_name sysname NOT NULL,
    table_name sysname NOT NULL,
    unit_id integer NOT NULL
);

CREATE TABLE
    #ctl_pairs
(
    a integer NOT NULL,
    b integer NOT NULL
);

CREATE TABLE
    #ctl_fkdef
(
    drop_text nvarchar(max) NOT NULL,
    add_text nvarchar(max) NOT NULL
);

CREATE TABLE
    #ctl_trg
(
    schema_name sysname NOT NULL,
    table_name sysname NOT NULL,
    trigger_name sysname NOT NULL
);

INSERT
    #ctl_state
(
    build,
    started,
    tick
)
SELECT
    build =
        CASE
            WHEN DB_ID(N'$(control_db)') IS NULL
            OR   $(retake_snapshot) = 1
            OR   NOT EXISTS
                 (
                     SELECT
                         1/0
                     FROM [master].dbo.fix_test_copy_catalog AS c
                     JOIN [master].sys.databases AS d
                       ON  d.name = c.copy_name
                       AND d.create_date = c.copy_create_date
                     WHERE c.copy_name = N'$(control_db)'
                 )
            THEN 1
            ELSE 0
        END,
    started = SYSDATETIME(),
    tick = SYSDATETIME();
GO

/*
The twin is made from a COPY_ONLY backup of the copy, in the default backup path of the instance (the registry value BackupDirectory when the server
does not report it), and the backup file is deleted after the restore (its extension is fttwin, so that the delete reaches no other file). Each
file of the copy is moved to the folder of its own file under a name of the twin. A copy with a file that is not a data or a log file (FILESTREAM, a
memory-optimized filegroup) stops the install with error 50017. The rows that the snapshot table holds for the name of the twin are deleted first, so a
build that stops half way leaves no snapshot, and the step refuses a twin with none. The restore replaces only a twin that the batch above found marked.
The twin gets the recovery model SIMPLE, and then the extended property fix_test_control_twin, and agent_workflows_copy with the value
<this instance>/<the twin>, like a copy that is marked for the step.
*/
DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @backup_dir nvarchar(512),
    @sep nvarchar(1),
    @file nvarchar(1024),
    @moves nvarchar(max),
    @other bigint,
    @sql nvarchar(max),
    @cutoff datetime = DATEADD(DAY, 1, GETDATE()),
    @exists_file integer = 0,
    @ms bigint;

IF @build = 1
BEGIN
    SELECT
        @backup_dir = CONVERT(nvarchar(512), SERVERPROPERTY(N'InstanceDefaultBackupPath'));

    IF @backup_dir IS NULL
    BEGIN
        EXECUTE master.dbo.xp_instance_regread
            N'HKEY_LOCAL_MACHINE',
            N'Software\Microsoft\MSSQLServer\MSSQLServer',
            N'BackupDirectory',
            @backup_dir OUTPUT;
    END;

    IF @backup_dir IS NULL
    BEGIN
        THROW 50017, N'The default backup path of the instance cannot be read, so the twin of $(copy_db) cannot be made.', 1;
    END;

    SELECT
        @sep = CASE WHEN CHARINDEX(N'\', @backup_dir) > 0 THEN N'\' ELSE N'/' END;

    IF RIGHT(@backup_dir, 1) NOT IN (N'\', N'/')
    BEGIN
        SELECT
            @backup_dir += @sep;
    END;

    SELECT
        @file = @backup_dir + N'$(control_db)' + N'.fttwin';

    SELECT
        @other = COUNT_BIG(*)
    FROM [$(copy_db)].sys.database_files AS f
    WHERE f.type NOT IN (0, 1);

    IF @other > 0
    BEGIN
        THROW 50017, N'$(copy_db) has a file that is not a data or a log file (FILESTREAM or a memory-optimized filegroup), so the twin cannot be made from a backup.', 1;
    END;

    SELECT
        @moves =
            STRING_AGG
            (
                CONVERT
                (
                    nvarchar(max),
                    N'MOVE N''' + REPLACE(f.name, N'''', N'''''') + N''' TO N'''
                    + REPLACE
                      (
                          LEFT(f.physical_name, LEN(f.physical_name) - CHARINDEX(CASE WHEN CHARINDEX(N'\', f.physical_name) > 0 THEN N'\' ELSE N'/' END, REVERSE(f.physical_name)) + 1)
                          + N'$(control_db)_' + CONVERT(nvarchar(10), f.file_id)
                          + CASE WHEN f.type = 1 THEN N'.ldf' WHEN f.file_id = 1 THEN N'.mdf' ELSE N'.ndf' END,
                          N'''',
                          N''''''
                      )
                    + N''''
                ),
                N', '
            )
    FROM [$(copy_db)].sys.database_files AS f;

    DELETE
        c
    FROM [master].dbo.fix_test_copy_catalog AS c
    WHERE c.copy_name = N'$(control_db)';

    IF DB_ID(N'$(control_db)') IS NOT NULL
    BEGIN
        ALTER DATABASE [$(control_db)] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;
    END;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'setup before the backup' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

    BEGIN TRY
        BACKUP DATABASE [$(copy_db)] TO DISK = @file WITH COPY_ONLY, INIT, FORMAT;

        UPDATE
            s
        SET
            @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
            s.tick = SYSDATETIME()
        FROM #ctl_state AS s;

        PRINT N'Twin build: ' + N'backup of the copy' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

        SELECT
            @sql = N'RESTORE DATABASE [$(control_db)] FROM DISK = N''' + REPLACE(@file, N'''', N'''''') + N''' WITH REPLACE, ' + @moves + N';';

        EXECUTE sys.sp_executesql
            @sql;

        UPDATE
            s
        SET
            @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
            s.tick = SYSDATETIME()
        FROM #ctl_state AS s;

        PRINT N'Twin build: ' + N'restore of the twin' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
    END TRY
    BEGIN CATCH
        EXECUTE master.sys.xp_delete_file 0, @backup_dir, N'fttwin', @cutoff, 0;

        THROW;
    END CATCH;

    EXECUTE master.sys.xp_delete_file 0, @backup_dir, N'fttwin', @cutoff, 0;

    CREATE TABLE
        #ctl_fe
    (
        file_exists integer NOT NULL,
        is_directory integer NOT NULL,
        parent_exists integer NOT NULL
    );

    INSERT
        #ctl_fe
    EXECUTE master.dbo.xp_fileexist
        @file;

    SELECT
        @exists_file = f.file_exists
    FROM #ctl_fe AS f;

    PRINT N'fix-test twin: backup file removed after the restore: ' + CASE WHEN @exists_file = 0 THEN N'yes' ELSE N'NO, remove ' + @file + N' by hand' END;

    ALTER DATABASE [$(control_db)] SET RECOVERY SIMPLE;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'removal of the backup file and recovery model SIMPLE' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
The restore brought every user of the copy into the twin, the agents' user with db_ddladmin included. This batch drops the agents' principal in
the twin and every member of it (a role: its members, nested roles included) and the roles that they own, so that the agents' login has no
access to the twin through them; step 6 below reads that it has none. fix_test gets a user of its own in the twin with the rights that it has in the
copy and no other: db_datareader, VIEW DEFINITION on the database and the database-level DENY EXECUTE. The user that the restore brought is dropped
and made again, so that no other right of the copy's user comes with it. Then the markers are set.
*/
DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @marker nvarchar(4000) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + DB_NAME(DB_ID(N'$(copy_db)')),
    @twin_mark nvarchar(4000) = CONVERT(nvarchar(128), SERVERPROPERTY(N'ServerName')) + N'/' + N'$(control_db)',
    @ms bigint;

IF @build = 1
BEGIN
    EXECUTE [$(control_db)].sys.sp_executesql
        N'
SET QUOTED_IDENTIFIER ON;

CREATE TABLE
    #ctl_p
(
    principal_id integer NOT NULL PRIMARY KEY,
    name sysname NOT NULL,
    type char(1) NOT NULL,
    depth integer NOT NULL
);

WITH
    members
(
    principal_id,
    name,
    type,
    depth
)
AS
(
    SELECT
        dp.principal_id,
        dp.name,
        dp.type,
        0
    FROM sys.database_principals AS dp
    WHERE dp.name = N''$(agents_principal)''

    UNION ALL

    SELECT
        m.principal_id,
        m.name,
        m.type,
        x.depth + 1
    FROM members AS x
    JOIN sys.database_role_members AS drm
      ON drm.role_principal_id = x.principal_id
    JOIN sys.database_principals AS m
      ON m.principal_id = drm.member_principal_id
    WHERE x.type = ''R''
)
INSERT
    #ctl_p
(
    principal_id,
    name,
    type,
    depth
)
SELECT
    mm.principal_id,
    MIN(mm.name),
    MIN(mm.type),
    MAX(mm.depth)
FROM members AS mm
GROUP BY
    mm.principal_id;

INSERT
    #ctl_p
(
    principal_id,
    name,
    type,
    depth
)
SELECT
    r.principal_id,
    r.name,
    r.type,
    1000
FROM sys.database_principals AS r
WHERE r.type = ''R''
AND   r.is_fixed_role = 0
AND   r.name <> N''public''
AND   EXISTS
      (
          SELECT
              1/0
          FROM #ctl_p AS p
          WHERE p.principal_id = r.owning_principal_id
      )
AND   NOT EXISTS
      (
          SELECT
              1/0
          FROM #ctl_p AS p
          WHERE p.principal_id = r.principal_id
      );

DELETE
    p
FROM #ctl_p AS p
JOIN sys.database_principals AS dp
  ON dp.principal_id = p.principal_id
WHERE dp.is_fixed_role = 1
OR    dp.name IN (N''dbo'', N''guest'', N''public'', N''INFORMATION_SCHEMA'', N''sys'');

DECLARE
    @drop nvarchar(max);

SELECT
    @drop =
        STRING_AGG
        (
            CONVERT(nvarchar(max), N''ALTER ROLE '' + QUOTENAME(r.name) + N'' DROP MEMBER '' + QUOTENAME(m.name) + N'';''),
            N'' ''
        )
FROM sys.database_role_members AS drm
JOIN #ctl_p AS r
  ON r.principal_id = drm.role_principal_id
JOIN sys.database_principals AS m
  ON m.principal_id = drm.member_principal_id;

IF @drop IS NOT NULL
BEGIN
    EXECUTE sys.sp_executesql @drop;
END;

SELECT
    @drop = NULL;

SELECT
    @drop =
        STUFF
        (
            (
                SELECT
                    N'' '' + CONVERT(nvarchar(max), CASE WHEN p.type = ''R'' THEN N''DROP ROLE '' ELSE N''DROP USER '' END + QUOTENAME(p.name) + N'';'')
                FROM #ctl_p AS p
                ORDER BY
                    CASE WHEN p.type = ''R'' THEN 1 ELSE 0 END,
                    p.depth DESC
                FOR XML PATH(N''''), TYPE
            ).value(N''./text()[1]'', N''nvarchar(max)''),
            1,
            1,
            N''''
        );

IF @drop IS NOT NULL
BEGIN
    EXECUTE sys.sp_executesql @drop;
END;

IF USER_ID(N''fix_test'') IS NOT NULL
BEGIN
    DROP USER fix_test;
END;

CREATE USER fix_test FOR LOGIN fix_test;
ALTER ROLE db_datareader ADD MEMBER fix_test;
GRANT VIEW DEFINITION TO fix_test;
DENY EXECUTE TO fix_test CASCADE;

IF EXISTS
(
    SELECT
        1/0
    FROM sys.extended_properties AS ep
    WHERE ep.class = 0
    AND   ep.name = N''fix_test_control_twin''
)
BEGIN
    EXECUTE sys.sp_dropextendedproperty @name = N''fix_test_control_twin'';
END;

EXECUTE sys.sp_addextendedproperty @name = N''fix_test_control_twin'', @value = @marker;

IF EXISTS
(
    SELECT
        1/0
    FROM sys.extended_properties AS ep
    WHERE ep.class = 0
    AND   ep.name = N''agent_workflows_copy''
)
BEGIN
    EXECUTE sys.sp_updateextendedproperty @name = N''agent_workflows_copy'', @value = @twin_mark;
END;
ELSE
BEGIN
    EXECUTE sys.sp_addextendedproperty @name = N''agent_workflows_copy'', @value = @twin_mark;
END;
',
        N'@marker nvarchar(4000), @twin_mark nvarchar(4000)',
        @marker = @marker,
        @twin_mark = @twin_mark;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'removal of the agents' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
The same read in the twin, which the step holds to the same check. A twin that is made in this run comes from a copy that passed. A twin of an
earlier install (retake_snapshot 0) can still hold a DENY to public that the copy had then.
*/
DECLARE
    @twin_denies nvarchar(max),
    @twin_denies_cut integer,
    @message nvarchar(2048),
    @read_denies nvarchar(max) = (SELECT d.read_denies FROM #fix_test_denies AS d);

EXECUTE [$(control_db)].sys.sp_executesql
    @read_denies,
    N'@denies nvarchar(max) OUTPUT',
    @denies = @twin_denies OUTPUT;

IF @twin_denies IS NOT NULL
BEGIN
    SELECT
        @twin_denies_cut = 1000 - LEN(REPLACE(LEFT(@twin_denies, 1000) COLLATE Latin1_General_100_BIN2, N'%', N'%%')) + LEN(LEFT(@twin_denies, 1000));

    SELECT
        @message =
            REPLACE
            (
                (
                      N'$(control_db), the twin of $(copy_db), has a DENY for fix_test, for public or for a role of fix_test that this script did not make, and the step refuses its control on the twin while it is there (no_other_deny): '
                    + LEFT(@twin_denies, @twin_denies_cut) + N'. Each one has to be revoked in $(control_db). Then run this again.'
                ) COLLATE Latin1_General_100_BIN2,
                N'%',
                N'%%'
            );

    THROW 50019, @message, 1;
END;
GO

/*
The change of the data in the twin. Every column of the type tinyint, smallint, int or bigint, and every column of the type date, datetime, datetime2,
smalldatetime or datetimeoffset, of each user table of the twin gets a keyed permutation: a Feistel network of three rounds over 2*h bits (the
smallest h with 2^(2h) above the range) with cycle walking, so that a value never leaves the range of its column and a permutation keeps uniqueness.
The round function of the half r and the round key k is two multiplies modulo the prime P = 2147483659 (the first prime above 2^31), with a XOR of the half between:
((((((r ^ k) * 1103515245) % P) ^ r) * 1597334677) % P) & (2^h - 1), with the constants as bigint, so the result is not negative and is below 2^h. It is not CHECKSUM:
CHECKSUM of an integer and a key is linear over XOR in the integer, so each round is affine, the whole network is x -> A x XOR c with an A that does not depend on
the keys, perm(x) XOR perm(y) is the same under any keys, and a large share of the values stays where it is. It is not a keyed SHA-256: that has the same
properties as this function and costs about 17 times as much (about 21 seconds per million distinct values on 2 CPUs, against about 1.25 seconds here), which is
about 37 minutes for the 106.5 million distinct values of the identity columns of a full StackOverflow2013 copy. The two multiplies with a XOR between them leave
no affine structure to the round (0 of 1000 linear triples and 0 of 2500 XOR patterns in the probe, and 0 to 2 fixed points of 5000 values over 12 key sets). A
variant that has read one changed value cannot work out others without reading them. The keys reach the statement only by the join to #ctl_keys.
No product can overflow a bigint (the largest value is 2^63 - 1 = 9.22e18): the half is below 2^20, because a column with a range of 2^40 or wider is left out
(the group's span is checked against 1099511627776 in the batch that makes the groups, and h is the smallest value with 2^(2h) above the span, so 2h is at most
40 and h at most 20); a key is below 2^31, because it is drawn as (CRYPT_GEN_RANDOM(4) as an integer & 2147483647) | 1073741824; so r ^ k is below 2^31, the first
product is at most 2147483647 * 1103515245 = 2.37e18, the XOR of its remainder (at most P - 1) with r is at most 2148532233, and the second product is at most
2148532233 * 1597334677 = 3.43e18.
- An integer: the values from 0 to the largest value of the column (of the group, below). Negative values and NULLs stay as they are.
- A date or time: the day number within the range of the column (the days from its smallest day to its largest, of the group), and the time of day
  (and the offset) is kept: the new value is the old one plus the change of day.
- A declared foreign key and the key that it references share one permutation (a group, with the union of their ranges), found by joining the columns
  of each declared key until no group changes. Every other column has a group of its own, so its own round keys.
- The permutation is made on the distinct values in #ctl_w (the pairs of a group and a value, read once for each table), as bigint, so the cycle walking never meets the range of a smaller type, and each column is then
  updated once with a join to it. The statements read the round keys from #ctl_keys and hold no key value.
- A column is left out, and named in a printed line, when it is a computed column, when a check constraint refers to it (the change could break the
  check), when it belongs to a memory-optimized or a temporal table or to a table with a GENERATED ALWAYS column, when its foreign key partner is not an integer or date column, when a member of
  its group is left out (the group is left out whole, so that a declared key still joins), when its range is 2^40 or wider, or when a table
  with an identity column fails in its group (below: the group is rolled back whole and left out). A column of a primary key or of a unique constraint is not
  left out: a permutation keeps the values distinct. The tables are kept as they are, with their keys, check constraints, indexes and views; the foreign keys are made again.
*/
SET QUOTED_IDENTIFIER ON;

DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @ms bigint,
    @ga nvarchar(max);

IF @build = 1
BEGIN
    INSERT
        #ctl_cols
    (
        object_id,
        column_id,
        schema_name,
        table_name,
        column_name,
        type_name,
        kind,
        is_identity,
        left_out
    )
    SELECT
        t.object_id,
        c.column_id,
        s.name,
        t.name,
        c.name,
        ty.name,
        CASE WHEN ty.name IN (N'tinyint', N'smallint', N'int', N'bigint') THEN 'I' ELSE 'D' END,
        c.is_identity,
        CASE
            WHEN t.is_memory_optimized = 1
            THEN N'a column of a memory-optimized table'
            WHEN t.temporal_type <> 0
            THEN N'a column of a temporal table'
            WHEN c.is_computed = 1
            THEN N'a computed column'
            WHEN EXISTS
                 (
                     SELECT
                         1/0
                     FROM [$(control_db)].sys.check_constraints AS cc
                     WHERE cc.parent_object_id = t.object_id
                     AND
                     (
                         cc.parent_column_id = c.column_id
                         OR EXISTS
                            (
                                SELECT
                                    1/0
                                FROM [$(control_db)].sys.sql_expression_dependencies AS d
                                WHERE d.referencing_id = cc.object_id
                                AND   d.referenced_id = t.object_id
                                AND   d.referenced_minor_id = c.column_id
                            )
                     )
                 )
            THEN N'a column under a check constraint'
        END
    FROM [$(control_db)].sys.tables AS t
    JOIN [$(control_db)].sys.schemas AS s
      ON s.schema_id = t.schema_id
    JOIN [$(control_db)].sys.columns AS c
      ON c.object_id = t.object_id
    JOIN [$(control_db)].sys.types AS ty
      ON ty.user_type_id = c.system_type_id
    WHERE t.is_ms_shipped = 0
    AND   ty.name IN (N'tinyint', N'smallint', N'int', N'bigint', N'date', N'datetime', N'datetime2', N'smalldatetime', N'datetimeoffset');

    /*
    A table with a GENERATED ALWAYS column is left out of the change, as a temporal table is: neither a rewrite nor an UPDATE keeps those values.
    The catalog column is new in SQL Server 2016, so it is read in dynamic SQL behind COL_LENGTH.
    */
    IF COL_LENGTH(N'[$(control_db)].sys.columns', N'generated_always_type') IS NOT NULL
    BEGIN
        SELECT
            @ga = N'UPDATE c SET c.left_out = @reason FROM #ctl_cols AS c WHERE c.left_out IS NULL AND EXISTS '
                + N'(SELECT 1/0 FROM sys.columns AS y WHERE y.object_id = c.object_id AND y.generated_always_type <> 0);';

        EXECUTE [$(control_db)].sys.sp_executesql
            @ga,
            N'@reason nvarchar(300)',
            @reason = N'a column of a table with a GENERATED ALWAYS column';
    END;

    /*
    A foreign key whose partner is not a column of this list (another type) leaves the column out. The pairs of the others are joined into groups.
    */
    UPDATE
        c
    SET
        c.left_out = N'the partner of its foreign key is not an integer or date column'
    FROM #ctl_cols AS c
    WHERE c.left_out IS NULL
    AND   EXISTS
          (
              SELECT
                  1/0
              FROM [$(control_db)].sys.foreign_key_columns AS fkc
              WHERE
              (
                  fkc.parent_object_id = c.object_id
                  AND fkc.parent_column_id = c.column_id
                  AND NOT EXISTS
                      (
                          SELECT
                              1/0
                          FROM #ctl_cols AS p
                          WHERE p.object_id = fkc.referenced_object_id
                          AND   p.column_id = fkc.referenced_column_id
                      )
              )
              OR
              (
                  fkc.referenced_object_id = c.object_id
                  AND fkc.referenced_column_id = c.column_id
                  AND NOT EXISTS
                      (
                          SELECT
                              1/0
                          FROM #ctl_cols AS p
                          WHERE p.object_id = fkc.parent_object_id
                          AND   p.column_id = fkc.parent_column_id
                      )
              )
          );

    INSERT
        #ctl_pairs
    (
        a,
        b
    )
    SELECT
        ch.col_id,
        pa.col_id
    FROM [$(control_db)].sys.foreign_key_columns AS fkc
    JOIN #ctl_cols AS ch
      ON  ch.object_id = fkc.parent_object_id
      AND ch.column_id = fkc.parent_column_id
    JOIN #ctl_cols AS pa
      ON  pa.object_id = fkc.referenced_object_id
      AND pa.column_id = fkc.referenced_column_id
    WHERE ch.col_id <> pa.col_id;

    UPDATE
        c
    SET
        c.group_id = c.col_id
    FROM #ctl_cols AS c;

    WHILE 1 = 1
    BEGIN
        UPDATE
            x
        SET
            x.group_id = y.group_id
        FROM #ctl_cols AS x
        JOIN #ctl_pairs AS p
          ON p.a = x.col_id
        JOIN #ctl_cols AS y
          ON y.col_id = p.b
        WHERE x.group_id > y.group_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            UPDATE
                x
            SET
                x.group_id = y.group_id
            FROM #ctl_cols AS x
            JOIN #ctl_pairs AS p
              ON p.b = x.col_id
            JOIN #ctl_cols AS y
              ON y.col_id = p.a
            WHERE x.group_id > y.group_id;

            IF ROWCOUNT_BIG() = 0
            BEGIN
                BREAK;
            END;
        END;
    END;

    UPDATE
        c
    SET
        c.left_out = N'a member of its group of foreign keys is left out'
    FROM #ctl_cols AS c
    WHERE c.left_out IS NULL
    AND   EXISTS
          (
              SELECT
                  1/0
              FROM #ctl_cols AS m
              WHERE m.group_id = c.group_id
              AND   m.left_out IS NOT NULL
          );

    /*
    The largest value of each integer column and the range of days of each date column, read in the twin one table at a time: one SELECT reads every
    such column of a table in one scan of it (a table of the size of Posts is read once, not once for each of its columns). The statement of a table
    holds one aggregate for each integer column (MAX) and two for each date column (MIN and MAX), and a CROSS APPLY (VALUES ...) turns the one row of
    aggregates into one row for each column in #ctl_range. A table with no row gives NULLs, as one column read alone does. A table with more than 500
    such columns is read in parts of 500 columns, one scan for each part. #ctl_range and #ctl_part are temp
    tables made before the loop: the statement runs in the twin and sees #ctl_range by its name. #ctl_part holds the columns of the part that the
    statement reads. The lists of the statement are made with FOR XML PATH and .value, which need QUOTED_IDENTIFIER ON, which the batch sets.
    */
    CREATE TABLE
        #ctl_range
    (
        col_id integer NOT NULL PRIMARY KEY,
        max_value bigint NULL,
        lo date NULL,
        hi date NULL
    );

    CREATE TABLE
        #ctl_part
    (
        col_id integer NOT NULL PRIMARY KEY,
        kind char(1) NOT NULL,
        column_name sysname NOT NULL
    );

    DECLARE
        @id integer,
        @sql nvarchar(max);

    WHILE 1 = 1
    BEGIN
        SELECT TOP (1)
            @id = c.col_id
        FROM #ctl_cols AS c
        WHERE c.left_out IS NULL
        AND   NOT EXISTS
              (
                  SELECT
                      1/0
                  FROM #ctl_range AS r
                  WHERE r.col_id = c.col_id
              )
        ORDER BY
            c.col_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            BREAK;
        END;

        DELETE
            p
        FROM #ctl_part AS p;

        INSERT
            #ctl_part
        WITH
            (TABLOCK)
        (
            col_id,
            kind,
            column_name
        )
        SELECT TOP (500)
            c.col_id,
            c.kind,
            c.column_name
        FROM #ctl_cols AS c
        WHERE c.object_id =
              (
                  SELECT
                      x.object_id
                  FROM #ctl_cols AS x
                  WHERE x.col_id = @id
              )
        AND   c.left_out IS NULL
        AND   NOT EXISTS
              (
                  SELECT
                      1/0
                  FROM #ctl_range AS r
                  WHERE r.col_id = c.col_id
              )
        ORDER BY
            c.col_id;

        SELECT
            @sql = N'INSERT #ctl_range WITH (TABLOCK) (col_id, max_value, lo, hi) SELECT v.col_id, v.max_value, v.lo, v.hi FROM (SELECT '
                 + STUFF
                   (
                       (
                           SELECT
                               N', ' + CONVERT
                               (
                                   nvarchar(max),
                                   CASE
                                       WHEN p.kind = 'I'
                                       THEN N'mx' + CONVERT(nvarchar(20), p.col_id) + N' = MAX(CONVERT(bigint, t.' + QUOTENAME(p.column_name) + N'))'
                                       ELSE N'lo' + CONVERT(nvarchar(20), p.col_id) + N' = MIN(CONVERT(date, t.' + QUOTENAME(p.column_name) + N')), '
                                          + N'hi' + CONVERT(nvarchar(20), p.col_id) + N' = MAX(CONVERT(date, t.' + QUOTENAME(p.column_name) + N'))'
                                   END
                               )
                           FROM #ctl_part AS p
                           ORDER BY
                               p.col_id
                           FOR XML PATH(N''), TYPE
                       ).value(N'./text()[1]', N'nvarchar(max)'),
                       1,
                       2,
                       N''
                   )
                 + N' FROM ' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.table_name) + N' AS t) AS a CROSS APPLY (VALUES '
                 + STUFF
                   (
                       (
                           SELECT
                               N', ' + CONVERT
                               (
                                   nvarchar(max),
                                   CASE
                                       WHEN p.kind = 'I'
                                       THEN N'(' + CONVERT(nvarchar(20), p.col_id) + N', a.mx' + CONVERT(nvarchar(20), p.col_id) + N', CONVERT(date, NULL), CONVERT(date, NULL))'
                                       ELSE N'(' + CONVERT(nvarchar(20), p.col_id) + N', CONVERT(bigint, NULL), a.lo' + CONVERT(nvarchar(20), p.col_id) + N', a.hi' + CONVERT(nvarchar(20), p.col_id) + N')'
                                   END
                               )
                           FROM #ctl_part AS p
                           ORDER BY
                               p.col_id
                           FOR XML PATH(N''), TYPE
                       ).value(N'./text()[1]', N'nvarchar(max)'),
                       1,
                       2,
                       N''
                   )
                 + N') AS v (col_id, max_value, lo, hi);'
        FROM #ctl_cols AS x
        WHERE x.col_id = @id;

        EXECUTE [$(control_db)].sys.sp_executesql
            @sql;
    END;

    UPDATE
        c
    SET
        c.max_value = r.max_value,
        c.lo = r.lo,
        c.hi = r.hi
    FROM #ctl_cols AS c
    JOIN #ctl_range AS r
      ON r.col_id = c.col_id;

    DROP TABLE #ctl_range;

    DROP TABLE #ctl_part;

    INSERT
        #ctl_groups
    (
        group_id,
        kind,
        span,
        lo,
        left_out
    )
    SELECT
        c.group_id,
        MIN(c.kind),
        CASE
            WHEN MIN(c.kind) = 'I'
            THEN MAX(c.max_value)
            ELSE CONVERT(bigint, DATEDIFF(DAY, MIN(c.lo), MAX(c.hi)))
        END,
        MIN(c.lo),
        MAX(c.left_out)
    FROM #ctl_cols AS c
    GROUP BY
        c.group_id;

    UPDATE
        g
    SET
        g.left_out = N'its range is 2^40 or wider'
    FROM #ctl_groups AS g
    WHERE g.left_out IS NULL
    AND   g.span >= 1099511627776;

    UPDATE
        c
    SET
        c.left_out = g.left_out
    FROM #ctl_cols AS c
    JOIN #ctl_groups AS g
      ON g.group_id = c.group_id
    WHERE c.left_out IS NULL
    AND   g.left_out IS NOT NULL;

    WHILE EXISTS
          (
              SELECT
                  1/0
              FROM #ctl_groups AS g
              WHERE g.left_out IS NULL
              AND   g.span IS NOT NULL
              AND   POWER(CONVERT(bigint, 2), 2 * g.h) <= g.span
          )
    BEGIN
        UPDATE
            g
        SET
            g.h += 1
        FROM #ctl_groups AS g
        WHERE g.left_out IS NULL
        AND   g.span IS NOT NULL
        AND   POWER(CONVERT(bigint, 2), 2 * g.h) <= g.span;
    END;

    /*
    The round keys: three for each group, from CRYPT_GEN_RANDOM, in this temp table only. They are at least 2^30, so a key has ten digits.
    */
    INSERT
        #ctl_keys
    (
        group_id,
        k1,
        k2,
        k3
    )
    SELECT
        g.group_id,
        (CONVERT(integer, CRYPT_GEN_RANDOM(4)) & 2147483647) | 1073741824,
        (CONVERT(integer, CRYPT_GEN_RANDOM(4)) & 2147483647) | 1073741824,
        (CONVERT(integer, CRYPT_GEN_RANDOM(4)) & 2147483647) | 1073741824
    FROM #ctl_groups AS g
    WHERE g.left_out IS NULL
    AND   g.span IS NOT NULL;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'columns, groups and ranges, and the round keys' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
The triggers and the foreign keys. The DML triggers of the user tables that are enabled are disabled for the change and enabled again after it, and the
database DDL trigger fix_test_no_switch of the copy, which came with the restore, is disabled for the change (a table or a constraint named with the word
switch would be refused by it, and the work table of an identity column is made and dropped under it) and enabled again after it. Every declared foreign
key of the twin is dropped here and made again at the end, WITH CHECK when it was trusted: the check of the made-again key is the proof that the shared
permutation of its two columns kept it whole. With the triggers disabled and the foreign keys dropped, the DELETE and the INSERT of the next batch fire no
trigger and no cascade.
*/
SET QUOTED_IDENTIFIER ON;

DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @sql nvarchar(max),
    @ms bigint;

IF @build = 1
BEGIN
    INSERT
        #ctl_trg
    (
        schema_name,
        table_name,
        trigger_name
    )
    SELECT
        s.name,
        t.name,
        tr.name
    FROM [$(control_db)].sys.triggers AS tr
    JOIN [$(control_db)].sys.tables AS t
      ON t.object_id = tr.parent_id
    JOIN [$(control_db)].sys.schemas AS s
      ON s.schema_id = t.schema_id
    WHERE tr.parent_class = 1
    AND   tr.is_disabled = 0;

    SELECT
        @sql =
            STRING_AGG
            (
                CONVERT(nvarchar(max), N'DISABLE TRIGGER ' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.trigger_name) + N' ON ' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.table_name) + N';'),
                N' '
            )
    FROM #ctl_trg AS x;

    IF @sql IS NOT NULL
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            @sql;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM [$(control_db)].sys.triggers AS tr
        WHERE 0 = tr.parent_class
        AND   tr.name = N'fix_test_no_switch'
    )
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            N'DISABLE TRIGGER fix_test_no_switch ON DATABASE;';
    END;

    INSERT
        #ctl_fkdef
    (
        drop_text,
        add_text
    )
    SELECT
        N'ALTER TABLE ' + QUOTENAME(cs.name) + N'.' + QUOTENAME(ct.name) + N' DROP CONSTRAINT ' + QUOTENAME(fk.name) + N';',
        N'ALTER TABLE ' + QUOTENAME(cs.name) + N'.' + QUOTENAME(ct.name)
        + CASE WHEN fk.is_not_trusted = 1 THEN N' WITH NOCHECK' ELSE N' WITH CHECK' END
        + N' ADD CONSTRAINT ' + QUOTENAME(fk.name) + N' FOREIGN KEY (' + pc.cols + N') REFERENCES '
        + QUOTENAME(rs.name) + N'.' + QUOTENAME(rt.name) + N' (' + rc.cols + N')'
        + N' ON DELETE ' + REPLACE(fk.delete_referential_action_desc, N'_', N' ')
        + N' ON UPDATE ' + REPLACE(fk.update_referential_action_desc, N'_', N' ') + N';'
        + CASE
              WHEN fk.is_disabled = 1
              THEN N' ALTER TABLE ' + QUOTENAME(cs.name) + N'.' + QUOTENAME(ct.name) + N' NOCHECK CONSTRAINT ' + QUOTENAME(fk.name) + N';'
              ELSE N''
          END
    FROM [$(control_db)].sys.foreign_keys AS fk
    JOIN [$(control_db)].sys.tables AS ct
      ON ct.object_id = fk.parent_object_id
    JOIN [$(control_db)].sys.schemas AS cs
      ON cs.schema_id = ct.schema_id
    JOIN [$(control_db)].sys.tables AS rt
      ON rt.object_id = fk.referenced_object_id
    JOIN [$(control_db)].sys.schemas AS rs
      ON rs.schema_id = rt.schema_id
    CROSS APPLY
    (
        SELECT
            cols =
                STUFF
                (
                    (
                        SELECT
                            N', ' + CONVERT(nvarchar(max), QUOTENAME(c.name))
                        FROM [$(control_db)].sys.foreign_key_columns AS fkc
                        JOIN [$(control_db)].sys.columns AS c
                          ON  c.object_id = fkc.parent_object_id
                          AND c.column_id = fkc.parent_column_id
                        WHERE fkc.constraint_object_id = fk.object_id
                        ORDER BY
                            fkc.constraint_column_id
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    2,
                    N''
                )
    ) AS pc
    CROSS APPLY
    (
        SELECT
            cols =
                STUFF
                (
                    (
                        SELECT
                            N', ' + CONVERT(nvarchar(max), QUOTENAME(c.name))
                        FROM [$(control_db)].sys.foreign_key_columns AS fkc
                        JOIN [$(control_db)].sys.columns AS c
                          ON  c.object_id = fkc.referenced_object_id
                          AND c.column_id = fkc.referenced_column_id
                        WHERE fkc.constraint_object_id = fk.object_id
                        ORDER BY
                            fkc.constraint_column_id
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    2,
                    N''
                )
    ) AS rc;

    SELECT
        @sql = STRING_AGG(CONVERT(nvarchar(max), d.drop_text), N' ')
    FROM #ctl_fkdef AS d;

    IF @sql IS NOT NULL
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            @sql;
    END;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'drop of the foreign keys and triggers' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
The change itself, in two passes. The first pass makes the permutation of every group, before any table changes. It reads each table that has member columns once: one
statement turns each row into one row for each member column (CROSS APPLY (VALUES ...)) and keeps the distinct (group, value) pairs in #ctl_w (an integer, or the day number
from the smallest day of the group), and a pair that an earlier table gave is ignored by the primary key. Then, one group at a time, #ctl_walk holds the values of the
group, each with its current value, which is its own value first. The statement that permutes it joins #ctl_keys on the group, and is repeated for the rows whose current
value is above the range until none is (the cycle walking). The values and their permutation go into #ctl_map, one table for every group, with a clustered primary key on
(group_id, old_value) and the current value of each. #ctl_w and #ctl_walk are emptied when every group is in #ctl_map.
The second pass changes the tables. The unit of change is a set of tables: the tables that share a group (a group whose members sit in two tables through a declared
key) are one unit, worked out as the connected components of the tables over their shared groups, so a group changes in all its tables or in none. A unit changes in one
transaction, in a TRY and a CATCH, one table at a time, and each table that has a member column is rewritten once:
- The rows of the table go to a work table in the twin (SELECT ... INTO, with every column that an INSERT can set: not a computed column and not a rowversion column),
  with each member column mapped through #ctl_map by a LEFT JOIN on (group_id, old_value) (a value with no row there stays as it is; an integer member is
  CONVERT(<its type>, cur_value), a date member is moved by the days between its value and its current value). The rows of the table are removed, they are inserted again
  WITH (TABLOCK) with an explicit column list (under SET IDENTITY_INSERT ON when the table has an identity column), the identity is reseeded where a TRUNCATE reset it, and
  the work table is dropped. The work table has a name with a new GUID in it, which no object of the copy has.
- The table is kept: no rebuild and no DROP TABLE. It keeps its IDENTITY property, every index, default, statistic, permission, extended property and trigger, and its
  schema-bound views and functions with their indexes (the twin holds the indexes of the copy as of the last install or retake, for every table). An identity column cannot
  be updated, so the rewrite is the way to change it; a table with no identity member is rewritten the same way, in place of one update for each member column.
- The rows are removed with TRUNCATE TABLE, which is minimally logged and deallocates the pages (a DELETE is logged row by row, and the insert that follows lands in a table
  full of ghost rows of the same transaction), when the catalog of the twin, read before the statement, allows it, and never by catching an error (an error dooms the
  transaction of the unit). The catalog refuses TRUNCATE for a table with no rows, a table that a foreign key references, a table that a schema-bound object references
  (sys.sql_expression_dependencies with is_schema_bound_reference = 1, and a referencing object that is not the table itself and has not the table as its parent: a computed
  column of the table is a row with the table as the referencing object, and a CHECK constraint of the table is one with the constraint as the referencing object and the
  table as its parent, and neither stops TRUNCATE, while a view or a function has no parent, so an indexed view or a schema-bound function still does), and a table that is published for replication (is_replicated, is_merge_published), tracked by
  CDC, system-versioned, a ledger table, memory-optimized, a FileTable, external, a node table or an edge table. The columns of sys.tables that an older version lacks
  are read through COL_LENGTH and dynamic SQL, so that the batch compiles on every version. Any other table is deleted from with DELETE FROM. TRUNCATE sets the identity
  back to its seed, so the last identity value of the table is read before the statement and, when the table had generated one, the identity is reseeded after the insert
  with DBCC CHECKIDENT to the further of that value and the value after the insert, in the direction of the increment: the identity of the twin is what the DELETE leaves.
- A table that the catalog sends to DELETE and that has an identity member keeps the work table path with DELETE, and its other member columns are mapped in that same
  rewrite. A table that the catalog sends to DELETE and that has no identity member is not rewritten (its rewrite would be fully logged anyway): it is updated once for each
  member column, with a join to #ctl_map and OPTION (MAXDOP 1).
- The stage lines of a table name its path: 'table <table> work table (<k> members)', 'table <table> truncate' or 'table <table> delete', 'table <table> insert' and
  'table <table> drop of the work table', or 'table <table> update (<k> members)'; the unit prints 'unit <n> commit'.
The DELETE fires no trigger and no cascade: the batch before this one disabled every enabled DML trigger of the user tables and dropped every declared foreign
key, so no trigger and no foreign key action stands in the way, and the database DDL trigger is disabled for the CREATE and the DROP of the work table.
Each statement of the change runs under the settings that an indexed view needs for a change of the table that it reads (QUOTED_IDENTIFIER, ANSI_NULLS,
ANSI_PADDING, ANSI_WARNINGS, CONCAT_NULL_YIELDS_NULL and ARITHABORT on, NUMERIC_ROUNDABORT off), set at the head of its own batch, so the session is as it was after it.
An error in a unit rolls the whole unit back, sets IDENTITY_INSERT off when it was on, prints a line that names the columns of the groups that have a member in the unit
with the error number and its text, marks them left out, and goes on with the next unit. #ctl_state is a temp table that the transaction changes, so the rollback undoes
the timer updates of the unit: after the rollback the timer is updated again and 'unit <n> rolled back <ms> ms' is printed, so that the next line does not count the time
of the failed unit.
*/
SET QUOTED_IDENTIFIER ON;

DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @g integer = 0,
    @h integer,
    @span bigint,
    @kind char(1),
    @lo date,
    @m nvarchar(30),
    @mask nvarchar(30),
    @members nvarchar(max),
    @from nvarchar(max),
    @sql nvarchar(max),
    @colid integer,
    @set nvarchar(400) = N'SET QUOTED_IDENTIFIER ON; SET ANSI_NULLS ON; SET ANSI_PADDING ON; SET ANSI_WARNINGS ON; SET CONCAT_NULL_YIELDS_NULL ON; SET ARITHABORT ON; SET NUMERIC_ROUNDABORT OFF; ',
    @unit integer,
    @unit_no integer = 0,
    @objid integer,
    @k bigint,
    @has_identity bit,
    @idname sysname,
    @idtype sysname,
    @work sysname,
    @target nvarchar(517),
    @columns nvarchar(max),
    @mapped nvarchar(max),
    @joins nvarchar(max),
    @identity_on nvarchar(517),
    @truncate bit,
    @tests nvarchar(max),
    @old numeric(38, 0),
    @incr numeric(38, 0),
    @cur numeric(38, 0),
    @reseed numeric(38, 0),
    @names nvarchar(max),
    @err_number integer,
    @err_message nvarchar(2048),
    @ms bigint,
    @distinct_count bigint,
    @rows bigint;

IF @build = 1
BEGIN
    /*
    The groups that are changed have live member columns: a group whose range is known and none of whose members is left out.
    */
    UPDATE
        c
    SET
        c.live = 1
    FROM #ctl_cols AS c
    JOIN #ctl_groups AS g
      ON g.group_id = c.group_id
    WHERE g.span IS NOT NULL
    AND   NOT EXISTS
          (
              SELECT
                  1/0
              FROM #ctl_cols AS x
              WHERE x.group_id = c.group_id
              AND   x.left_out IS NOT NULL
          );

    /*
    The distinct values, one read for each table that has live member columns. Each row of the table turns into one row for each member column (CROSS APPLY (VALUES ...)),
    and the statement keeps the distinct (group, value) pairs of every group that has a member in the table: an integer from 0 up, or the day number from the group's smallest
    day. A NULL (and a negative integer) gives no pair. A group whose members sit in more than one table gets the union: the primary key of #ctl_w ignores a pair that an
    earlier table gave, and SQL Server prints "Duplicate key was ignored." after that table, which is expected.
    */
    SET @objid = 0;

    WHILE 1 = 1
    BEGIN
        SELECT TOP (1)
            @objid = c.object_id,
            @target = QUOTENAME(c.schema_name) + N'.' + QUOTENAME(c.table_name)
        FROM #ctl_cols AS c
        WHERE c.live = 1
        AND   c.object_id > @objid
        ORDER BY
            c.object_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            BREAK;
        END;

        SELECT
            @members =
                STRING_AGG
                (
                    CONVERT
                    (
                        nvarchar(max),
                        N'(' + CONVERT(nvarchar(20), c.group_id) + N', '
                        + CASE
                              WHEN c.kind = 'I'
                              THEN N'CASE WHEN t.' + QUOTENAME(c.column_name) + N' >= 0 THEN CONVERT(bigint, t.' + QUOTENAME(c.column_name) + N') END'
                              ELSE N'CASE WHEN t.' + QUOTENAME(c.column_name) + N' IS NOT NULL THEN CONVERT(bigint, DATEDIFF(DAY, CONVERT(date, N''' + CONVERT(nvarchar(8), g.lo, 112) + N''', 112), CONVERT(date, t.' + QUOTENAME(c.column_name) + N'))) END'
                          END
                        + N')'
                    ),
                    N', '
                )
        FROM #ctl_cols AS c
        JOIN #ctl_groups AS g
          ON g.group_id = c.group_id
        WHERE c.object_id = @objid
        AND   c.live = 1;

        SELECT
            @names =
                STRING_AGG
                (
                    CONVERT(nvarchar(max), x.group_id),
                    N', '
                )
        FROM
        (
            SELECT DISTINCT
                c.group_id
            FROM #ctl_cols AS c
            WHERE c.object_id = @objid
            AND   c.live = 1
        ) AS x;

        SELECT
            @sql = N'INSERT #ctl_w (group_id, old_value) SELECT DISTINCT u.group_id, u.v FROM ' + @target + N' AS t CROSS APPLY (VALUES ' + @members + N') AS u (group_id, v) WHERE u.v IS NOT NULL; SET @rows = ROWCOUNT_BIG();';

        EXECUTE [$(control_db)].sys.sp_executesql
            @sql,
            N'@rows bigint OUTPUT',
            @rows = @rows OUTPUT;

        UPDATE
            s
        SET
            @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
            s.tick = SYSDATETIME()
        FROM #ctl_state AS s;

        PRINT N'Twin build: ' + N'distinct values table ' + @target + N' groups ' + @names + N' (' + CONVERT(nvarchar(20), @rows) + N' new values)' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
    END;

    /*
    The permutation of every group, before any table changes. #ctl_walk takes the distinct values of the group from #ctl_w, each with its current value, which is its own value
    first. The statement that permutes it joins #ctl_keys on the group, and is repeated for the rows whose current value is above the range until none is (the cycle walking).
    The values and their permutation then go into #ctl_map.
    */
    WHILE 1 = 1
    BEGIN
        SELECT TOP (1)
            @g = g.group_id,
            @h = g.h,
            @span = g.span,
            @kind = g.kind,
            @lo = g.lo
        FROM #ctl_groups AS g
        WHERE g.group_id > @g
        AND   g.span IS NOT NULL
        AND   NOT EXISTS
              (
                  SELECT
                      1/0
                  FROM #ctl_cols AS c
                  WHERE c.group_id = g.group_id
                  AND   c.left_out IS NOT NULL
              )
        ORDER BY
            g.group_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            BREAK;
        END;

        TRUNCATE TABLE #ctl_walk;

        INSERT
            #ctl_walk
        WITH
            (TABLOCK)
        (
            old_value,
            cur_value
        )
        SELECT
            w.old_value,
            w.old_value
        FROM #ctl_w AS w
        WHERE w.group_id = @g;

        SELECT
            @distinct_count = ROWCOUNT_BIG();

        UPDATE
            s
        SET
            @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
            s.tick = SYSDATETIME()
        FROM #ctl_state AS s;

        PRINT N'Twin build: ' + N'group ' + CONVERT(nvarchar(20), @g) + N' distinct values (' + CONVERT(nvarchar(20), @distinct_count) + N' values)' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

        SELECT
            @m = CONVERT(nvarchar(30), POWER(CONVERT(bigint, 2), @h)),
            @mask = CONVERT(nvarchar(30), POWER(CONVERT(bigint, 2), @h) - 1);

        SELECT
            @from =
                N' FROM #ctl_walk AS w CROSS JOIN #ctl_keys AS k'
                + N' CROSS APPLY (SELECT l = w.cur_value / ' + @m + N', r = w.cur_value % ' + @m + N') AS x0'
                + N' CROSS APPLY (SELECT l = x0.r, r = x0.l ^ (((((((x0.r ^ k.k1) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x0.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask + N')) AS x1'
                + N' CROSS APPLY (SELECT l = x1.r, r = x1.l ^ (((((((x1.r ^ k.k2) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x1.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask + N')) AS x2'
                + N' CROSS APPLY (SELECT l = x2.r, r = x2.l ^ (((((((x2.r ^ k.k3) * CONVERT(bigint, 1103515245)) % CONVERT(bigint, 2147483659)) ^ x2.r) * CONVERT(bigint, 1597334677)) % CONVERT(bigint, 2147483659)) & ' + @mask + N')) AS x3';

        SELECT
            @sql = N'UPDATE w SET w.cur_value = x3.l * ' + @m + N' + x3.r' + @from + N' WHERE k.group_id = @g; '
                 + N'WHILE EXISTS (SELECT 1/0 FROM #ctl_walk AS w WHERE w.cur_value > @span) BEGIN UPDATE w SET w.cur_value = x3.l * ' + @m + N' + x3.r' + @from
                 + N' WHERE k.group_id = @g AND w.cur_value > @span; END;';

        EXECUTE sys.sp_executesql
            @sql,
            N'@g integer, @span bigint',
            @g = @g,
            @span = @span;

        INSERT
            #ctl_map
        WITH
            (TABLOCK)
        (
            group_id,
            old_value,
            cur_value
        )
        SELECT
            @g,
            w.old_value,
            w.cur_value
        FROM #ctl_walk AS w;

        UPDATE
            s
        SET
            @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
            s.tick = SYSDATETIME()
        FROM #ctl_state AS s;

        PRINT N'Twin build: ' + N'group ' + CONVERT(nvarchar(20), @g) + N' permutation (' + CONVERT(nvarchar(20), @distinct_count) + N' values)' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
    END;

    /*
    #ctl_map holds every value of every group now, so the pairs of #ctl_w and the last group of #ctl_walk give their pages back to tempdb before the tables change.
    */
    TRUNCATE TABLE #ctl_w;

    TRUNCATE TABLE #ctl_walk;

    /*
    The tables of the live columns are the tables to change, and the tables that share a group are one unit: a table starts as a unit of its own, named by its object id, and
    takes the smallest unit of any table that shares a group with it, until none moves.
    */

    INSERT
        #ctl_tabs
    WITH
        (TABLOCK)
    (
        object_id,
        schema_name,
        table_name,
        unit_id
    )
    SELECT
        c.object_id,
        MIN(c.schema_name),
        MIN(c.table_name),
        c.object_id
    FROM #ctl_cols AS c
    WHERE c.live = 1
    GROUP BY
        c.object_id;

    WHILE 1 = 1
    BEGIN
        UPDATE
            t
        SET
            t.unit_id = x.unit_id
        FROM #ctl_tabs AS t
        JOIN
        (
            SELECT
                object_id = c.object_id,
                unit_id = MIN(u.unit_id)
            FROM #ctl_cols AS c
            JOIN #ctl_cols AS d
              ON  d.group_id = c.group_id
              AND d.live = 1
            JOIN #ctl_tabs AS u
              ON u.object_id = d.object_id
            WHERE c.live = 1
            GROUP BY
                c.object_id
        ) AS x
          ON x.object_id = t.object_id
        WHERE x.unit_id < t.unit_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            BREAK;
        END;
    END;

    SET @unit = 0;

    WHILE 1 = 1
    BEGIN
        SELECT TOP (1)
            @unit = t.unit_id
        FROM #ctl_tabs AS t
        WHERE t.unit_id > @unit
        ORDER BY
            t.unit_id;

        IF ROWCOUNT_BIG() = 0
        BEGIN
            BREAK;
        END;

        SELECT
            @unit_no += 1,
            @identity_on = NULL;

        BEGIN TRY
            BEGIN TRANSACTION;

            /*
            The tables of the unit, one at a time.
            */
            SET @objid = 0;

            WHILE 1 = 1
            BEGIN
                SELECT TOP (1)
                    @objid = t.object_id,
                    @target = QUOTENAME(t.schema_name) + N'.' + QUOTENAME(t.table_name)
                FROM #ctl_tabs AS t
                WHERE t.unit_id = @unit
                AND   t.object_id > @objid
                ORDER BY
                    t.object_id;

                IF ROWCOUNT_BIG() = 0
                BEGIN
                    BREAK;
                END;

                SELECT
                    @idname = NULL,
                    @idtype = NULL;

                SELECT
                    @idname = c.column_name,
                    @idtype = c.type_name
                FROM #ctl_cols AS c
                WHERE c.object_id = @objid
                AND   c.live = 1
                AND   c.is_identity = 1;

                SELECT
                    @k = COUNT_BIG(*)
                FROM #ctl_cols AS c
                WHERE c.object_id = @objid
                AND   c.live = 1;

                SELECT
                    @has_identity =
                        CASE
                            WHEN EXISTS
                                 (
                                     SELECT
                                         1/0
                                     FROM [$(control_db)].sys.columns AS y
                                     WHERE y.object_id = @objid
                                     AND   y.is_identity = 1
                                 )
                            THEN 1
                            ELSE 0
                        END;

                SELECT
                    @tests =
                        STUFF
                        (
                            (
                                SELECT
                                    N' OR ' + CONVERT(nvarchar(max), v.test)
                                FROM
                                (
                                    VALUES
                                        (N'is_replicated', N't.is_replicated = 1'),
                                        (N'is_merge_published', N't.is_merge_published = 1'),
                                        (N'is_tracked_by_cdc', N't.is_tracked_by_cdc = 1'),
                                        (N'temporal_type', N't.temporal_type <> 0'),
                                        (N'ledger_type', N't.ledger_type <> 0'),
                                        (N'is_memory_optimized', N't.is_memory_optimized = 1'),
                                        (N'is_filetable', N't.is_filetable = 1'),
                                        (N'is_external', N't.is_external = 1'),
                                        (N'is_node', N't.is_node = 1'),
                                        (N'is_edge', N't.is_edge = 1')
                                ) AS v (col, test)
                                WHERE COL_LENGTH(N'sys.tables', v.col) IS NOT NULL
                                FOR XML PATH(N''), TYPE
                            ).value(N'./text()[1]', N'nvarchar(max)'),
                            1,
                            4,
                            N''
                        );

                SELECT
                    @sql =
                        @set + N'SELECT @truncate = CASE WHEN EXISTS (SELECT 1 FROM ' + @target + N') '
                        + N'AND NOT EXISTS (SELECT 1 FROM sys.tables AS t WHERE t.object_id = @objid AND (' + @tests + N')) '
                        + N'AND NOT EXISTS (SELECT 1 FROM sys.foreign_keys AS f WHERE f.referenced_object_id = @objid) '
                        + N'AND NOT EXISTS (SELECT 1/0 FROM sys.sql_expression_dependencies AS d WHERE d.referenced_id = @objid AND d.is_schema_bound_reference = 1 '
                        + N'AND d.referencing_id <> @objid AND NOT EXISTS (SELECT 1/0 FROM sys.objects AS o WHERE o.object_id = d.referencing_id AND o.parent_object_id = @objid)) '
                        + N'THEN 1 ELSE 0 END, '
                        + N'@old = (SELECT CONVERT(numeric(38, 0), i.last_value) FROM sys.identity_columns AS i WHERE i.object_id = @objid), '
                        + N'@incr = (SELECT CONVERT(numeric(38, 0), i.increment_value) FROM sys.identity_columns AS i WHERE i.object_id = @objid);';

                EXECUTE [$(control_db)].sys.sp_executesql
                    @sql,
                    N'@objid integer, @truncate bit OUTPUT, @old numeric(38, 0) OUTPUT, @incr numeric(38, 0) OUTPUT',
                    @objid = @objid,
                    @truncate = @truncate OUTPUT,
                    @old = @old OUTPUT,
                    @incr = @incr OUTPUT;

                /*
                A table that the catalog sends to DELETE and that has no identity member is not rewritten: one update for each member column, one thread each.
                */
                IF @truncate = 0
                AND @idname IS NULL
                BEGIN
                    SET @colid = 0;

                    WHILE 1 = 1
                    BEGIN
                        SELECT TOP (1)
                            @colid = c.col_id,
                            @sql =
                                @set + N'UPDATE t SET t.' + QUOTENAME(c.column_name) + N' = '
                                + CASE
                                      WHEN c.kind = 'I'
                                      THEN N'CONVERT(' + c.type_name + N', w.cur_value)'
                                      ELSE N'DATEADD(DAY, CONVERT(integer, w.cur_value - w.old_value), t.' + QUOTENAME(c.column_name) + N')'
                                  END
                                + N' FROM ' + @target + N' AS t JOIN #ctl_map AS w ON w.group_id = ' + CONVERT(nvarchar(20), c.group_id) + N' AND w.old_value = '
                                + CASE
                                      WHEN c.kind = 'I'
                                      THEN N't.' + QUOTENAME(c.column_name)
                                      ELSE N'DATEDIFF(DAY, CONVERT(date, N''' + CONVERT(nvarchar(8), g.lo, 112) + N''', 112), CONVERT(date, t.' + QUOTENAME(c.column_name) + N'))'
                                  END
                                + N' OPTION (MAXDOP 1);'
                        FROM #ctl_cols AS c
                        JOIN #ctl_groups AS g
                          ON g.group_id = c.group_id
                        WHERE c.object_id = @objid
                        AND   c.live = 1
                        AND   c.col_id > @colid
                        ORDER BY
                            c.col_id;

                        IF ROWCOUNT_BIG() = 0
                        BEGIN
                            BREAK;
                        END;

                        EXECUTE [$(control_db)].sys.sp_executesql
                            @sql;
                    END;

                    UPDATE
                        s
                    SET
                        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                        s.tick = SYSDATETIME()
                    FROM #ctl_state AS s;

                    PRINT N'Twin build: ' + N'table ' + @target + N' update (' + CONVERT(nvarchar(20), @k) + N' members)' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

                    CONTINUE;
                END;

                /*
                The rewrite: the columns that an INSERT can set, each member column mapped through #ctl_map by its own LEFT JOIN, and the work table.
                */
                SELECT
                    @columns =
                        STUFF
                        (
                            (
                                SELECT
                                    N', ' + CONVERT(nvarchar(max), QUOTENAME(k.name))
                                FROM [$(control_db)].sys.columns AS k
                                WHERE k.object_id = @objid
                                AND   k.is_computed = 0
                                AND   k.is_column_set = 0
                                AND   k.system_type_id <> 189
                                ORDER BY
                                    k.column_id
                                FOR XML PATH(N''), TYPE
                            ).value(N'./text()[1]', N'nvarchar(max)'),
                            1,
                            2,
                            N''
                        ),
                    @mapped =
                        STUFF
                        (
                            (
                                SELECT
                                    N', ' +
                                    CONVERT
                                    (
                                        nvarchar(max),
                                        CASE
                                            WHEN m.col_id IS NULL
                                            THEN N't.' + QUOTENAME(k.name)
                                            WHEN m.kind = 'I'
                                            THEN N'CASE WHEN w' + CONVERT(nvarchar(20), m.col_id) + N'.old_value IS NULL THEN t.' + QUOTENAME(k.name) + N' ELSE CONVERT(' + m.type_name + N', w' + CONVERT(nvarchar(20), m.col_id) + N'.cur_value) END AS ' + QUOTENAME(k.name)
                                            ELSE N'CASE WHEN w' + CONVERT(nvarchar(20), m.col_id) + N'.old_value IS NULL THEN t.' + QUOTENAME(k.name) + N' ELSE DATEADD(DAY, CONVERT(integer, w' + CONVERT(nvarchar(20), m.col_id) + N'.cur_value - w' + CONVERT(nvarchar(20), m.col_id) + N'.old_value), t.' + QUOTENAME(k.name) + N') END AS ' + QUOTENAME(k.name)
                                        END
                                    )
                                FROM [$(control_db)].sys.columns AS k
                                LEFT JOIN #ctl_cols AS m
                                  ON  m.object_id = k.object_id
                                  AND m.column_id = k.column_id
                                  AND m.live = 1
                                WHERE k.object_id = @objid
                                AND   k.is_computed = 0
                                AND   k.is_column_set = 0
                                AND   k.system_type_id <> 189
                                ORDER BY
                                    k.column_id
                                FOR XML PATH(N''), TYPE
                            ).value(N'./text()[1]', N'nvarchar(max)'),
                            1,
                            2,
                            N''
                        ),
                    @joins =
                        ISNULL
                        (
                            (
                                SELECT
                                    CONVERT
                                    (
                                        nvarchar(max),
                                        N' LEFT JOIN #ctl_map AS w' + CONVERT(nvarchar(20), c.col_id) + N' ON w' + CONVERT(nvarchar(20), c.col_id) + N'.group_id = ' + CONVERT(nvarchar(20), c.group_id)
                                        + N' AND w' + CONVERT(nvarchar(20), c.col_id) + N'.old_value = '
                                        + CASE
                                              WHEN c.kind = 'I'
                                              THEN N'CONVERT(bigint, t.' + QUOTENAME(c.column_name) + N')'
                                              ELSE N'DATEDIFF(DAY, CONVERT(date, N''' + CONVERT(nvarchar(8), g.lo, 112) + N''', 112), CONVERT(date, t.' + QUOTENAME(c.column_name) + N'))'
                                          END
                                    )
                                FROM #ctl_cols AS c
                                JOIN #ctl_groups AS g
                                  ON g.group_id = c.group_id
                                WHERE c.object_id = @objid
                                AND   c.live = 1
                                ORDER BY
                                    c.col_id
                                FOR XML PATH(N''), TYPE
                            ).value(N'./text()[1]', N'nvarchar(max)'),
                            N''
                        );

                SELECT
                    @work = N'ctl_work_' + REPLACE(CONVERT(nvarchar(36), NEWID()), N'-', N'');

                SELECT
                    @sql =
                        @set + N'SELECT ' + @mapped + N' INTO dbo.' + QUOTENAME(@work) + N' FROM ' + @target + N' AS t' + @joins + N';';

                EXECUTE [$(control_db)].sys.sp_executesql
                    @sql;

                UPDATE
                    s
                SET
                    @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                    s.tick = SYSDATETIME()
                FROM #ctl_state AS s;

                PRINT N'Twin build: ' + N'table ' + @target + N' work table (' + CONVERT(nvarchar(20), @k) + N' members)' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';


                SELECT
                    @sql = @set + CASE WHEN @truncate = 1 THEN N'TRUNCATE TABLE ' ELSE N'DELETE FROM ' END + @target + N';';

                EXECUTE [$(control_db)].sys.sp_executesql
                    @sql;

                UPDATE
                    s
                SET
                    @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                    s.tick = SYSDATETIME()
                FROM #ctl_state AS s;

                PRINT N'Twin build: ' + N'table ' + @target + CASE WHEN @truncate = 1 THEN N' truncate' ELSE N' delete' END + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

                SELECT
                    @identity_on = CASE WHEN @has_identity = 1 THEN @target END;

                SELECT
                    @sql =
                        @set + CASE WHEN @has_identity = 1 THEN N'SET IDENTITY_INSERT ' + @target + N' ON; ' ELSE N'' END + N'INSERT ' + @target + N' WITH (TABLOCK) (' + @columns + N') SELECT ' + @columns + N' FROM dbo.' + QUOTENAME(@work)
                        + N'; DECLARE @inserted bigint = @@ROWCOUNT; ' + CASE WHEN @has_identity = 1 THEN N'SET IDENTITY_INSERT ' + @target + N' OFF; ' ELSE N'' END
                        + N'IF @inserted <> (SELECT COUNT_BIG(*) FROM dbo.' + QUOTENAME(@work) + N') BEGIN THROW 50000, N''the rows of the work table were not all inserted again'', 1; END;';

                EXECUTE [$(control_db)].sys.sp_executesql
                    @sql;

                UPDATE
                    s
                SET
                    @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                    s.tick = SYSDATETIME()
                FROM #ctl_state AS s;

                PRINT N'Twin build: ' + N'table ' + @target + N' insert' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

                SELECT
                    @identity_on = NULL;

                IF @truncate = 1
                AND @old IS NOT NULL
                BEGIN
                    SELECT
                        @sql = @set + N'SELECT @cur = CONVERT(numeric(38, 0), IDENT_CURRENT(N''' + REPLACE(@target, N'''', N'''''') + N'''));';

                    EXECUTE [$(control_db)].sys.sp_executesql
                        @sql,
                        N'@cur numeric(38, 0) OUTPUT',
                        @cur = @cur OUTPUT;

                    SELECT
                        @reseed =
                            CASE
                                WHEN @incr > 0 AND @cur > @old THEN @cur
                                WHEN @incr < 0 AND @cur < @old THEN @cur
                                ELSE @old
                            END;

                    SELECT
                        @sql = @set + N'DBCC CHECKIDENT (N''' + REPLACE(@target, N'''', N'''''') + N''', RESEED, ' + CONVERT(nvarchar(40), @reseed) + N') WITH NO_INFOMSGS;';

                    EXECUTE [$(control_db)].sys.sp_executesql
                        @sql;
                END;

                SELECT
                    @sql = @set + N'DROP TABLE dbo.' + QUOTENAME(@work) + N';';

                EXECUTE [$(control_db)].sys.sp_executesql
                    @sql;

                UPDATE
                    s
                SET
                    @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                    s.tick = SYSDATETIME()
                FROM #ctl_state AS s;

                PRINT N'Twin build: ' + N'table ' + @target + N' drop of the work table' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
            END;

            COMMIT TRANSACTION;

            UPDATE
                s
            SET
                @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                s.tick = SYSDATETIME()
            FROM #ctl_state AS s;

            PRINT N'Twin build: ' + N'unit ' + CONVERT(nvarchar(20), @unit_no) + N' commit' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

        END TRY
        BEGIN CATCH
            SELECT
                @err_number = ERROR_NUMBER(),
                @err_message = ERROR_MESSAGE();

            IF @@TRANCOUNT > 0
            BEGIN
                ROLLBACK TRANSACTION;
            END;

            IF @identity_on IS NOT NULL
            BEGIN
                BEGIN TRY
                    SELECT
                        @sql = N'SET IDENTITY_INSERT ' + @identity_on + N' OFF;';

                    EXECUTE [$(control_db)].sys.sp_executesql
                        @sql;
                END TRY
                BEGIN CATCH
                    PRINT N'fix-test twin: IDENTITY_INSERT on ' + @identity_on + N' could not be set off: Msg ' + CONVERT(nvarchar(20), ERROR_NUMBER()) + N', ' + LEFT(ERROR_MESSAGE(), 400);
                END CATCH;

                SELECT
                    @identity_on = NULL;
            END;

            SELECT
                @names =
                    STRING_AGG(CONVERT(nvarchar(max), c.schema_name + N'.' + c.table_name + N'.' + c.column_name), N', ')
            FROM #ctl_cols AS c
            JOIN #ctl_tabs AS t
              ON t.object_id = c.object_id
            WHERE t.unit_id = @unit
            AND   c.live = 1;

            PRINT N'fix-test twin: the groups of ' + ISNULL(LEFT(@names, 1500), N'?') + N' could not be changed and are left as they are: Msg ' + CONVERT(nvarchar(20), @err_number) + N', ' + LEFT(@err_message, 400);

            UPDATE
                c
            SET
                c.left_out = N'its group could not be changed: Msg ' + CONVERT(nvarchar(20), @err_number) + N', ' + LEFT(@err_message, 150)
            FROM #ctl_cols AS c
            JOIN #ctl_tabs AS t
              ON t.object_id = c.object_id
            WHERE t.unit_id = @unit
            AND   c.live = 1
            AND   c.left_out IS NULL;

            UPDATE
                g
            SET
                g.left_out = N'its group could not be changed'
            FROM #ctl_groups AS g
            WHERE g.left_out IS NULL
            AND   EXISTS
                  (
                      SELECT
                          1/0
                      FROM #ctl_cols AS c
                      JOIN #ctl_tabs AS t
                        ON t.object_id = c.object_id
                      WHERE c.group_id = g.group_id
                      AND   c.live = 1
                      AND   t.unit_id = @unit
                  );

            UPDATE
                s
            SET
                @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
                s.tick = SYSDATETIME()
            FROM #ctl_state AS s;

            PRINT N'Twin build: ' + N'unit ' + CONVERT(nvarchar(20), @unit_no) + N' rolled back' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
        END CATCH;
    END;
END;
GO

/*
The foreign keys are made again (the check of a trusted key is the proof that its two columns kept one permutation), the triggers that were enabled
are enabled again where they still exist, and the database DDL trigger is enabled. Then the columns that were left out are named, and the time that
the twin took is printed.
*/
DECLARE
    @build bit = (SELECT s.build FROM #ctl_state AS s),
    @sql nvarchar(max),
    @left nvarchar(max),
    @left_count bigint,
    @changed bigint,
    @groups bigint,
    @ms bigint;

IF @build = 1
BEGIN
    SELECT
        @sql = STRING_AGG(CONVERT(nvarchar(max), d.add_text), N' ')
    FROM #ctl_fkdef AS d;

    IF @sql IS NOT NULL
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            @sql;
    END;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'foreign keys made again' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

    SELECT
        @sql = NULL;

    SELECT
        @sql =
            STRING_AGG
            (
                CONVERT(nvarchar(max), N'ENABLE TRIGGER ' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.trigger_name) + N' ON ' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.table_name) + N';'),
                N' '
            )
    FROM #ctl_trg AS x
    WHERE OBJECT_ID(N'[$(control_db)].' + QUOTENAME(x.schema_name) + N'.' + QUOTENAME(x.trigger_name), N'TR') IS NOT NULL;

    IF @sql IS NOT NULL
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            @sql;
    END;

    IF EXISTS
    (
        SELECT
            1/0
        FROM [$(control_db)].sys.triggers AS tr
        WHERE 0 = tr.parent_class
        AND   tr.name = N'fix_test_no_switch'
    )
    BEGIN
        EXECUTE [$(control_db)].sys.sp_executesql
            N'ENABLE TRIGGER fix_test_no_switch ON DATABASE;';
    END;

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'triggers enabled again' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';

    SELECT
        @left_count = COUNT_BIG(*),
        @left =
            STRING_AGG(CONVERT(nvarchar(max), c.schema_name + N'.' + c.table_name + N'.' + c.column_name + N' (' + c.left_out + N')'), N', ')
    FROM #ctl_cols AS c
    WHERE c.left_out IS NOT NULL;

    SELECT
        @changed = COUNT_BIG(*)
    FROM #ctl_cols AS c
    JOIN #ctl_groups AS g
      ON g.group_id = c.group_id
    WHERE c.left_out IS NULL
    AND   g.span IS NOT NULL;

    SELECT
        @groups = COUNT_BIG(*)
    FROM #ctl_groups AS g
    WHERE g.left_out IS NULL
    AND   g.span IS NOT NULL;

    PRINT N'fix-test twin: columns changed: ' + CONVERT(nvarchar(20), @changed) + N' in ' + CONVERT(nvarchar(20), @groups) + N' group(s)';
    PRINT N'fix-test twin: columns left out: ' + CONVERT(nvarchar(20), @left_count) + N': ' + ISNULL(LEFT(@left, 3500), N'none');
END;
GO

/*
The proof of the twin (step 6, for the twin): each login that maps to agents_principal (the list of #fix_test_agents, made above) reads whether it can
reach the twin, as itself: HAS_DBACCESS, and a try of USE in its own session. Any 1 stops the install with error 50018: a login that is a sysadmin or the
owner of the twin, a guest user that is enabled in the twin, or a user that the drop of the agents' principal did not reach. It runs at every install, also
over a twin that was left as it is.
*/
DECLARE
    @i integer = 1,
    @max integer = (SELECT MAX(a.id) FROM #fix_test_agents AS a),
    @login sysname,
    @access integer,
    @use integer,
    @message nvarchar(2048),
    @ms bigint;

WHILE @i <= @max
BEGIN
    SELECT
        @login = a.login_name
    FROM #fix_test_agents AS a
    WHERE a.id = @i;

    SELECT
        @access = 1,
        @use = 1;

    EXECUTE AS LOGIN = @login;

    SELECT
        @access = ISNULL(HAS_DBACCESS(N'$(control_db)'), 1);

    BEGIN TRY
        EXECUTE sys.sp_executesql
            N'USE [$(control_db)];';
    END TRY
    BEGIN CATCH
        SELECT
            @use = 0;
    END CATCH;

    REVERT;

    IF @access + @use > 0
    BEGIN
        SELECT
            @message =
                REPLACE
                (
                    (
                          N'The login ' + @login + N', which maps to $(agents_principal), can reach the twin $(control_db) (HAS_DBACCESS ' + CONVERT(nvarchar(1), @access)
                        + N', USE ' + CONVERT(nvarchar(1), @use) + N'). The twin is for the step only: take the access from that login (a sysadmin or the owner of the twin passes every drop of a user, and a guest user that is enabled in the twin gives access) and run this again.'
                    ) COLLATE Latin1_General_100_BIN2,
                    N'%',
                    N'%%'
                );

        THROW 50018, @message, 1;
    END;

    SELECT
        @i += 1;
END;

IF (SELECT s.build FROM #ctl_state AS s) = 1
BEGIN
    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'proof that the agents cannot reach the twin' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
The snapshot of the twin, by the same SELECT as the snapshot of the copy (fix_test.CATALOG_SELECT), read in the twin as it is after the change: the step compares the twin with this row the way it compares the copy with its own. It replaces every row of the name of the twin
and is written only when the twin was made by this run. The name of the twin is the name of its snapshot, with the create_date of the twin.
*/
USE [$(control_db)];
GO

SET QUOTED_IDENTIFIER ON;

DECLARE
    @twin_build bit = (SELECT s.build FROM #ctl_state AS s),
    @copy_name sysname = DB_NAME(),
    @copy_create_date datetime =
    (
        SELECT
            d.create_date
        FROM sys.databases AS d
        WHERE d.database_id = DB_ID()
    ),
    @ms bigint;

IF @twin_build = 1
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
            STUFF
            (
                (
                    SELECT
                        N',' +
                        CONVERT
                        (
                            nvarchar(max),
                            CONCAT
                            (
                                c.column_id, N':', c.name, N':', c.user_type_id, N':', c.max_length, N':', c.precision, N':', c.scale, N':',
                                c.is_nullable, N':', c.is_computed, N':', c.is_identity, N':', c.collation_name, N':',
                                CONVERT(varchar(64), HASHBYTES('SHA2_256', cc.definition), 2)
                            )
                        )
                    FROM sys.columns AS c
                    LEFT JOIN sys.computed_columns AS cc
                      ON  cc.object_id = c.object_id
                      AND cc.column_id = c.column_id
                    WHERE c.object_id = o.object_id
                    ORDER BY
                        c.column_id
                    FOR XML PATH(N''), TYPE
                ).value(N'./text()[1]', N'nvarchar(max)'),
                1,
                1,
                N''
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
                STUFF
                (
                    (
                        SELECT
                            N',' +
                            CASE
                                WHEN o.type = 'U'
                                THEN CONVERT(nvarchar(max), pt.hobt_id)
                            END
                        FROM sys.partitions AS pt
                        WHERE pt.object_id = o.object_id
                        AND   pt.index_id IN (0, 1)
                        ORDER BY
                            pt.partition_number
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
                )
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
                STUFF
                (
                    (
                        SELECT
                            N',' + CONVERT(nvarchar(max), CONVERT(nvarchar(4000), r.value))
                        FROM sys.partition_range_values AS r
                        WHERE r.function_id = pf.function_id
                        ORDER BY
                            r.boundary_id
                        FOR XML PATH(N''), TYPE
                    ).value(N'./text()[1]', N'nvarchar(max)'),
                    1,
                    1,
                    N''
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

    UPDATE
        s
    SET
        @ms = DATEDIFF(MILLISECOND, s.tick, SYSDATETIME()),
        s.tick = SYSDATETIME()
    FROM #ctl_state AS s;

    PRINT N'Twin build: ' + N'snapshot row of the twin' + N' ' + CONVERT(nvarchar(20), @ms) + N' ms';
END;
GO

/*
Back in the copy for the batches that follow, which read it. The total time of the twin and the size of its log file with its used space (sys.database_files and
sys.dm_db_log_space_usage, read in the twin) are printed after the lines of the stages, and the round keys are dropped.
*/
USE [$(copy_db)];
GO

DECLARE
    @started datetime2(3) = (SELECT s.started FROM #ctl_state AS s),
    @twin_built bit = (SELECT s.build FROM #ctl_state AS s),
    @log_size decimal(19,1),
    @log_used decimal(19,1);

IF @twin_built = 1
BEGIN
    EXECUTE [$(control_db)].sys.sp_executesql
        N'SELECT @size_mb = (SELECT CONVERT(decimal(19,1), SUM(f.size) * 8 / 1024.0) FROM sys.database_files AS f WHERE f.type = 1), @used_mb = (SELECT CONVERT(decimal(19,1), u.used_log_space_in_bytes / 1048576.0) FROM sys.dm_db_log_space_usage AS u);',
        N'@size_mb decimal(19,1) OUTPUT, @used_mb decimal(19,1) OUTPUT',
        @size_mb = @log_size OUTPUT,
        @used_mb = @log_used OUTPUT;

    PRINT N'Twin build: total ' + CONVERT(nvarchar(20), DATEDIFF(MILLISECOND, @started, SYSDATETIME())) + N' ms';
    PRINT N'Twin build: log file of the twin ' + CONVERT(nvarchar(30), @log_size) + N' MB size, ' + CONVERT(nvarchar(30), @log_used) + N' MB used';
    PRINT N'fix-test twin: built in ' + CONVERT(nvarchar(20), DATEDIFF(MILLISECOND, @started, SYSDATETIME())) + N' ms';
END;
ELSE
BEGIN
    PRINT N'fix-test twin: left as it is (retake_snapshot=0 over a twin that this script made)';
END;

DROP TABLE #ctl_keys;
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
