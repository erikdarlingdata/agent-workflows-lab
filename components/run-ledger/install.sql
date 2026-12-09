/*
 ____              _              _
|  _ \ _   _ _ __ | |    ___  __| | __ _  ___ _ __
| |_) | | | | '_ \| |   / _ \/ _` |/ _` |/ _ \ '__|
|  _ <| |_| | | | | |__|  __/ (_| | (_| |  __/ |
|_| \_\\__,_|_| |_|_____\___|\__,_|\__, |\___|_|
                                   |___/

Copyright 2026 Darling Data, LLC

run-ledger: a record of each workflow run and each step that changes something.

Run this script in the database that holds the ledger. It is safe to run again:
tables are created only when they are missing, procedures use CREATE OR ALTER,
roles are created only when they are missing, and no data is touched.

All times are stored as UTC. A time that a caller passes is a datetimeoffset, and
it is converted to UTC, so a caller that gives an offset cannot be misread. A time
that a procedure returns is a datetimeoffset with the offset +00:00. The README is
the contract.

Version 1. The IF OBJECT_ID guards skip a table that exists, so a later version
that changes a table shape must alter the table in its own script.

Objects:
    dbo.run_ledger_run            one row for each run
    dbo.run_ledger_step           one row for each effect key
    dbo.run_ledger_start_run      start a run, or find the run again on a retry
    dbo.run_ledger_finish_run     end a run
    dbo.run_ledger_begin_step     claim an effect: tells the caller go, or not
    dbo.run_ledger_finish_step    end a claim
    dbo.run_ledger_read_runs      read the runs of a window, as rows or as JSON
    run_ledger_writer             role: EXECUTE on all five procedures
    run_ledger_reader             role: EXECUTE on run_ledger_read_runs only
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

/*
The run table. run_key is the key that the engine gives each run, and it is
compared byte for byte. It is never a date key: a second run on one day is a
second run. status is running until finish_run ends the run, and then it is
succeeded, failed or incomplete (#418: the run finished and its report went out,
but some of its checks did not run). started_by says why the run began: schedule,
manual or retry.
*/
IF OBJECT_ID(N'dbo.run_ledger_run', N'U') IS NULL
BEGIN
    CREATE TABLE
        dbo.run_ledger_run
    (
        run_key nvarchar(200) COLLATE Latin1_General_100_BIN2 NOT NULL,
        workflow_name sysname NOT NULL,
        scheduled_for datetime2(3) NULL,
        started_at datetime2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        finished_at datetime2(3) NULL,
        status varchar(20) NOT NULL DEFAULT 'running',
        attempts integer NOT NULL DEFAULT 1,
        started_by varchar(20) NOT NULL DEFAULT 'schedule',
        CONSTRAINT
            pk_run_ledger_run
        PRIMARY KEY CLUSTERED
            (run_key),
        CONSTRAINT
            ck_run_ledger_run_status
        CHECK
            (status IN ('running', 'succeeded', 'failed', 'incomplete')),
        CONSTRAINT
            ck_run_ledger_run_started_by
        CHECK
            (started_by IN ('schedule', 'manual', 'retry')),
        CONSTRAINT
            ck_run_ledger_run_finished
        CHECK
            (
                (status = 'running' AND finished_at IS NULL)
                OR
                (status <> 'running' AND finished_at IS NOT NULL)
            )
    );
END;
GO

/*
The status CHECK (#418), found by what it checks and not by its name: a CHECK whose
only reference, by sys.sql_expression_dependencies, is the status column. A CHECK on
status and another column (ck_run_ledger_run_finished reads finished_at, and a CHECK
made by hand may read attempts) is never touched, and neither is
ck_run_ledger_run_started_by. A CHECK that reads status through a function is not a
status CHECK either: it is kept as it is, and the standard CHECK is added beside it.
A table made by hand can hold the status CHECK under a system name or another name,
and more than one. Every such CHECK that lacks incomplete is dropped by its own name.
ck_run_ledger_run_status is added unless a CHECK on status alone already has its
exact stored definition (#430). The word incomplete in a hand CHECK is not enough,
because status <> 'incomplete' holds the word and refuses it. A CHECK that lists
incomplete but is disabled or not trusted is enabled again with WITH CHECK, or a
status that is not a status could be stored. A NOT FOR REPLICATION CHECK stays not
trusted after WITH CHECK, so it is enabled only when it is disabled. All of it is
one transaction, so a failure leaves the old CHECK and not a table with none. A
table with no status CHECK, from a failed swap or a CHECK dropped by hand, gets it
added. A table whose status CHECK is the standard one, enabled and trusted, and a
table this script just made, change nothing, so a second run of this script is a
no-op.

The name is taken (#430). A CHECK named ck_run_ledger_run_status on status alone
whose text is not the standard text (the same four words in another order, or the
text of a SQL Server version that stores it another way) is dropped with the others
before the standard CHECK is added under that name, or the add would fail with error
2714 on every install. The standard CHECK is added only when no other status CHECK
has the standard text, so with one under another name nothing is added. An object
of that name that is not a CHECK on status alone (a CHECK that reads status and
another column, a CHECK on another table in dbo) is not ours to drop: the script stops
with error 50060 before it changes anything, and the message names it. A CHECK of
that name in another schema is left alone and the standard CHECK is added beside it.
*/
SET NOCOUNT, XACT_ABORT ON;

DECLARE
    @table_id integer = OBJECT_ID(N'dbo.run_ledger_run', N'U'),
    @status_column_id integer = COLUMNPROPERTY(OBJECT_ID(N'dbo.run_ledger_run', N'U'), N'status', N'ColumnId'),
    @drop nvarchar(max) = N'',
    @enable nvarchar(max) = N'',
    @has_standard bit = 0;

DECLARE
    @status_checks table
(
    check_name sysname NOT NULL,
    lists_incomplete bit NOT NULL,
    is_standard bit NOT NULL,
    needs_enable bit NOT NULL
);

INSERT
    @status_checks
(
    check_name,
    lists_incomplete,
    is_standard,
    needs_enable
)
SELECT
    cc.name,
    IIF(cc.definition LIKE N'%incomplete%', 1, 0),
    IIF
    (
        cc.definition COLLATE Latin1_General_BIN2 =
            N'([status]=''incomplete'' OR [status]=''failed'' OR [status]=''succeeded'' OR [status]=''running'')',
        1,
        0
    ),
    IIF(cc.is_disabled = 1 OR (cc.is_not_trusted = 1 AND cc.is_not_for_replication = 0), 1, 0)
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = @table_id
AND   EXISTS
(
    SELECT
        1/0
    FROM sys.sql_expression_dependencies AS d
    WHERE d.referencing_id = cc.object_id
    AND   d.referenced_id = @table_id
    AND   d.referenced_minor_id = @status_column_id
)
AND   NOT EXISTS
(
    SELECT
        1/0
    FROM sys.sql_expression_dependencies AS d
    WHERE d.referencing_id = cc.object_id
    AND   (d.referenced_id <> @table_id OR d.referenced_minor_id <> @status_column_id)
);

IF OBJECT_ID(N'dbo.ck_run_ledger_run_status') IS NOT NULL
AND NOT EXISTS
(
    SELECT
        1/0
    FROM @status_checks AS sc
    WHERE sc.check_name = N'ck_run_ledger_run_status'
)
BEGIN
    THROW 50060, N'install: ck_run_ledger_run_status exists but is not a CHECK on the status column of dbo.run_ledger_run alone, so it is not the status CHECK and is not dropped. Rename or drop it, then install again.', 1;
END;

/*
A status CHECK without incomplete goes by its name, and so does a CHECK under the
standard name whose text is not the standard text, because the add below needs the
name (#430)
*/
SELECT
    @drop += N'ALTER TABLE dbo.run_ledger_run DROP CONSTRAINT ' + QUOTENAME(sc.check_name) + N';'
FROM @status_checks AS sc
WHERE sc.lists_incomplete = 0
OR    (sc.check_name = N'ck_run_ledger_run_status' AND sc.is_standard = 0);

SELECT
    @enable += N'ALTER TABLE dbo.run_ledger_run WITH CHECK CHECK CONSTRAINT ' + QUOTENAME(sc.check_name) + N';'
FROM @status_checks AS sc
WHERE sc.lists_incomplete = 1
AND   sc.needs_enable = 1
AND   NOT (sc.check_name = N'ck_run_ledger_run_status' AND sc.is_standard = 0);

IF EXISTS
(
    SELECT
        1/0
    FROM @status_checks AS sc
    WHERE sc.is_standard = 1
)
BEGIN
    SELECT
        @has_standard = 1;
END;

IF @drop <> N''
OR @enable <> N''
OR @has_standard = 0
BEGIN
    BEGIN TRY
        BEGIN TRANSACTION;

        IF @drop <> N''
        BEGIN
            EXECUTE sys.sp_executesql
                @drop;
        END;

        IF @enable <> N''
        BEGIN
            EXECUTE sys.sp_executesql
                @enable;
        END;

        IF @has_standard = 0
        BEGIN
            ALTER TABLE
                dbo.run_ledger_run
            ADD CONSTRAINT
                ck_run_ledger_run_status
            CHECK
                (status IN ('running', 'succeeded', 'failed', 'incomplete'));
        END;

        COMMIT TRANSACTION;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
The index serves the workflow and the schedule time. started_at is an included
column, not a key, so the start branch of read_runs reads the rows of one workflow.
*/
IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.indexes AS i
    WHERE i.object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   i.name = N'ix_run_ledger_run_workflow'
)
BEGIN
    CREATE INDEX
        ix_run_ledger_run_workflow
    ON dbo.run_ledger_run
    (
        workflow_name,
        scheduled_for
    )
    INCLUDE
    (
        started_at,
        finished_at,
        status
    );
END;
GO

/*
The step table. The primary key is the effect key, so the table itself allows
one claim for each effect. Two callers that race on one effect key cannot both
insert a row, whatever the procedures do. A retry in a new run takes over the
row, so run_key and step_name show the latest attempt, and attempts counts all.
status is started, finished or failed. Only started and finished hold the claim.
stale_after_seconds is the stale limit of the claim. The call that gets go sets
it, so a later caller cannot shorten the limit of a claim that someone else holds.
*/
IF OBJECT_ID(N'dbo.run_ledger_step', N'U') IS NULL
BEGIN
    CREATE TABLE
        dbo.run_ledger_step
    (
        effect_key nvarchar(400) COLLATE Latin1_General_100_BIN2 NOT NULL,
        run_key nvarchar(200) COLLATE Latin1_General_100_BIN2 NOT NULL,
        step_name sysname NOT NULL,
        started_at datetime2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        finished_at datetime2(3) NULL,
        status varchar(20) NOT NULL DEFAULT 'started',
        attempts integer NOT NULL DEFAULT 1,
        stale_after_seconds integer NOT NULL DEFAULT 3600,
        CONSTRAINT
            pk_run_ledger_step
        PRIMARY KEY CLUSTERED
            (effect_key),
        CONSTRAINT
            fk_run_ledger_step_run
        FOREIGN KEY
            (run_key)
        REFERENCES
            dbo.run_ledger_run (run_key),
        CONSTRAINT
            ck_run_ledger_step_status
        CHECK
            (status IN ('started', 'finished', 'failed')),
        CONSTRAINT
            ck_run_ledger_step_stale
        CHECK
            (stale_after_seconds >= 1),
        CONSTRAINT
            ck_run_ledger_step_finished
        CHECK
            (
                (status = 'started' AND finished_at IS NULL)
                OR
                (status <> 'started' AND finished_at IS NOT NULL)
            )
    );
END;
GO

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.indexes AS i
    WHERE i.object_id = OBJECT_ID(N'dbo.run_ledger_step', N'U')
    AND   i.name = N'ix_run_ledger_step_run'
)
BEGIN
    CREATE INDEX
        ix_run_ledger_step_run
    ON dbo.run_ledger_step
        (run_key)
    INCLUDE
    (
        step_name,
        started_at,
        finished_at,
        status
    );
END;
GO

/*
Start a run. A second call with the same run_key changes nothing, except that a
run that ended as failed or incomplete is opened again and its attempts count goes up. The
started_at and the started_by of the first start stay.

Result: one row. status is ok. decision is one of
    started            a new run
    restarted          a failed or incomplete run was opened again
    resumed            the run was already running
    already_succeeded  the run already ended as succeeded
Any other outcome is an error.
*/
CREATE OR ALTER PROCEDURE
    dbo.run_ledger_start_run
(
    @workflow_name nvarchar(4000), /*the workflow, for example morning-check, 128 characters at most*/
    @run_key nvarchar(4000), /*the key that the engine gives this run, for example its execution id, 200 characters at most. Never a date key*/
    @scheduled_for datetimeoffset(3) = NULL, /*the time the schedule meant this run to start, with its offset, NULL for a manual run*/
    @started_by varchar(20) = 'schedule' /*why the run began: schedule, manual or retry*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;
    SET IMPLICIT_TRANSACTIONS OFF;

    DECLARE
        @decision varchar(20) = NULL,
        @existing_workflow sysname = NULL,
        @existing_status varchar(20) = NULL,
        @scheduled_utc datetime2(3) = NULL;

    BEGIN TRY
        /*
        Validation: a run with no name or key cannot be found again, and a name or
        key longer than its column would be cut short and match another run
        */
        IF NULLIF(LTRIM(RTRIM(@workflow_name)), N'') IS NULL
        OR NULLIF(LTRIM(RTRIM(@run_key)), N'') IS NULL
        OR LEN(@workflow_name) > 128
        OR LEN(@run_key) > 200
        BEGIN
            THROW 50010, N'run_ledger_start_run: @workflow_name and @run_key are required, 128 and 200 characters at most.', 1;
        END;

        IF @started_by IS NULL
        OR @started_by NOT IN ('schedule', 'manual', 'retry')
        BEGIN
            THROW 50012, N'run_ledger_start_run: @started_by must be schedule, manual or retry.', 1;
        END;

        /* Store the schedule time as UTC */
        SELECT
            @scheduled_utc = CONVERT(datetime2(3), SWITCHOFFSET(@scheduled_for, '+00:00'));

        /*
        Insert the run when no row has the key. The range lock makes racing callers
        queue, and the primary key is the backstop.
        */
        INSERT INTO
            dbo.run_ledger_run
        (
            run_key,
            workflow_name,
            scheduled_for,
            started_by
        )
        SELECT
            run_key = @run_key,
            workflow_name = @workflow_name,
            scheduled_for = @scheduled_utc,
            started_by = @started_by
        WHERE NOT EXISTS
        (
            SELECT
                1/0
            FROM dbo.run_ledger_run AS r WITH (UPDLOCK, HOLDLOCK)
            WHERE r.run_key = @run_key
        );

        IF ROWCOUNT_BIG() = 1
        BEGIN
            SELECT
                @decision = 'started';
        END;
        ELSE
        BEGIN
            /* The run exists. A failed or incomplete run of the same workflow is opened again, because a retry may build the whole list (#418) */
            UPDATE
                r
            SET
                r.status = 'running',
                r.finished_at = NULL,
                r.attempts = r.attempts + 1
            FROM dbo.run_ledger_run AS r
            WHERE r.run_key = @run_key
            AND   r.workflow_name = @workflow_name
            AND   r.status IN ('failed', 'incomplete');

            IF ROWCOUNT_BIG() = 1
            BEGIN
                SELECT
                    @decision = 'restarted';
            END;
        END;

        IF @decision IS NULL
        BEGIN
            SELECT
                @existing_workflow = r.workflow_name,
                @existing_status = r.status
            FROM dbo.run_ledger_run AS r
            WHERE r.run_key = @run_key;

            IF @existing_workflow <> @workflow_name
            BEGIN
                THROW 50011, N'run_ledger_start_run: this run_key belongs to another workflow.', 1;
            END;

            SELECT
                @decision =
                    CASE
                        WHEN @existing_status = 'succeeded'
                        THEN 'already_succeeded'
                        ELSE 'resumed'
                    END;
        END;

        SELECT
            status = 'ok',
            decision = @decision,
            run_key = r.run_key,
            workflow_name = r.workflow_name,
            scheduled_for = TODATETIMEOFFSET(r.scheduled_for, '+00:00'),
            started_at = TODATETIMEOFFSET(r.started_at, '+00:00'),
            run_status = r.status,
            attempts = r.attempts,
            started_by = r.started_by
        FROM dbo.run_ledger_run AS r
        WHERE r.run_key = @run_key;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
End a run as succeeded, failed or incomplete. A second call with the same status
changes nothing. A different status after the run ended is an error, and so is
succeeded or incomplete while a step of the run is still started. incomplete
(#418) means the run finished and its report went out, but some checks did not run.

Result: one row. status is ok. changed is 1 when this call ended the run.
*/
CREATE OR ALTER PROCEDURE
    dbo.run_ledger_finish_run
(
    @run_key nvarchar(4000), /*the key that start_run got*/
    @run_status varchar(20) = 'succeeded' /*succeeded, failed or incomplete*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;
    SET IMPLICIT_TRANSACTIONS OFF;

    DECLARE
        @changed bit = 0,
        @existing_status varchar(20) = NULL;

    BEGIN TRY
        /* Validation */
        /*
        Only the three lower-case words. The database collation ignores case, and
        IN and = ignore trailing blanks, so the compare is binary and a trailing
        blank is refused by its own test: 'Incomplete' and 'incomplete ' would
        otherwise be stored as sent and refused later by every reader.
        */
        IF @run_status IS NULL
        OR @run_status COLLATE Latin1_General_100_BIN2 NOT IN ('succeeded', 'failed', 'incomplete')
        OR @run_status LIKE '% '
        BEGIN
            THROW 50020, N'run_ledger_finish_run: @run_status must be succeeded, failed or incomplete.', 1;
        END;

        IF NOT EXISTS
        (
            SELECT
                1/0
            FROM dbo.run_ledger_run AS r
            WHERE r.run_key = @run_key
        )
        BEGIN
            THROW 50021, N'run_ledger_finish_run: no run has this run_key.', 1;
        END;

        /*
        One statement ends the run. A run that reports success while a step is
        started did not finish its work, so the check for a started step is in the
        same UPDATE, and its range lock on the run's steps stops a step from
        beginning between the check and the update.
        */
        UPDATE
            r
        SET
            r.status = @run_status,
            r.finished_at = SYSUTCDATETIME()
        FROM dbo.run_ledger_run AS r
        WHERE r.run_key = @run_key
        AND   r.status = 'running'
        AND
        (
            @run_status = 'failed'
            OR
            NOT EXISTS
            (
                SELECT
                    1/0
                FROM dbo.run_ledger_step AS s WITH (UPDLOCK, HOLDLOCK)
                WHERE s.run_key = r.run_key
                AND   s.status = 'started'
            )
        );

        IF ROWCOUNT_BIG() = 1
        BEGIN
            SELECT
                @changed = 1;
        END;
        ELSE
        BEGIN
            SELECT
                @existing_status = r.status
            FROM dbo.run_ledger_run AS r
            WHERE r.run_key = @run_key;

            /* The run is still running, so the started step is why nothing changed */
            IF @existing_status = 'running'
            BEGIN
                THROW 50022, N'run_ledger_finish_run: a step of this run is still started.', 1;
            END;

            IF @existing_status <> @run_status
            BEGIN
                THROW 50023, N'run_ledger_finish_run: the run already ended with another status.', 1;
            END;
        END;

        SELECT
            status = 'ok',
            changed = @changed,
            run_key = r.run_key,
            run_status = r.status,
            finished_at = TODATETIMEOFFSET(r.finished_at, '+00:00')
        FROM dbo.run_ledger_run AS r
        WHERE r.run_key = @run_key;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
Claim an effect before the step does it. Call this before the step changes
anything, and run the effect only when decision is go.

decision is one of
    go            the caller holds the claim: do the effect, then finish_step
    already_done  an earlier call finished this effect: skip it
    in_progress   another caller holds a claim that is not stale: do not run
    stale         a claim started more than its stale limit ago and never ended,
                  so the effect may or may not have happened: do not run, unless
                  the effect is safe to repeat, then pass @take_over_stale = 1

The stale limit belongs to the claim. The call that gets go stores its
@stale_after_seconds with the claim, and every later caller is judged by that
stored limit, whatever it passes. A caller cannot shorten the limit of a claim
that someone else holds.

A claim that ended as failed is free, and the next caller gets go. Taking over
a stale claim also returns go, and the row shows attempts above 1.

Two callers that race on one effect key cannot both get go. The insert takes a
range lock on the key, and the primary key of the table is the backstop.
Call this outside a transaction of your own, so that the claim is saved at once.
Inside a transaction it raises 50033, because a crash before the commit would
lose the claim and the retry would get go. A session with IMPLICIT_TRANSACTIONS
ON and no open transaction is fine: the procedure turns the setting off for its
own statements, so the claim commits on its own, and the setting comes back when
the procedure ends.

Result: one row. status is ok. Any other outcome is an error, and a caller that
gets an error must not run the effect. A caller that is T-SQL can also read the
decision from @decision and the attempt number from @attempts, because
INSERT ... EXECUTE runs the procedure inside a transaction and so cannot call it.
@attempts is the number of the claim this call holds, and it is NULL unless the
decision is go. Give it to finish_step.
*/
CREATE OR ALTER PROCEDURE
    dbo.run_ledger_begin_step
(
    @run_key nvarchar(4000), /*the key that start_run got, 200 characters at most*/
    @step_name nvarchar(4000), /*the step, for example send-report, 128 characters at most*/
    @effect_key nvarchar(4000), /*names the effect itself, for example send-report:2026-12-05, the same in every retry, 400 characters at most*/
    @stale_after_seconds integer = 3600, /*the stale limit stored with the claim when this call gets go: a started claim older than this is stale*/
    @take_over_stale bit = 0, /*1 lets a caller take a stale claim, for an effect that is safe to repeat*/
    @decision varchar(20) = NULL OUTPUT, /*the decision, also in the result row*/
    @attempts integer = NULL OUTPUT /*the attempt number of the claim this call holds, NULL unless the decision is go: give it to finish_step*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;
    SET IMPLICIT_TRANSACTIONS OFF;

    DECLARE
        @now datetime2(3) = SYSUTCDATETIME(),
        @existing_status varchar(20) = NULL,
        @existing_started datetime2(3) = NULL,
        @existing_limit integer = NULL;

    BEGIN TRY
        SELECT
            @decision = NULL,
            @attempts = NULL;

        /*
        Validation. A key longer than its column would be cut short, and two long
        keys with the same start would be one effect, so a long key is an error.
        */
        IF NULLIF(LTRIM(RTRIM(@run_key)), N'') IS NULL
        OR NULLIF(LTRIM(RTRIM(@step_name)), N'') IS NULL
        OR NULLIF(LTRIM(RTRIM(@effect_key)), N'') IS NULL
        OR LEN(@run_key) > 200
        OR LEN(@step_name) > 128
        OR LEN(@effect_key) > 400
        BEGIN
            THROW 50030, N'run_ledger_begin_step: @run_key, @step_name and @effect_key are required, 200, 128 and 400 characters at most.', 1;
        END;

        IF @stale_after_seconds IS NULL
        OR @stale_after_seconds < 1
        OR @take_over_stale IS NULL
        BEGIN
            THROW 50031, N'run_ledger_begin_step: @stale_after_seconds must be 1 or more, and @take_over_stale cannot be NULL.', 1;
        END;

        /*
        A claim inside the caller's transaction is lost when the caller dies before
        the commit, and the retry then gets go for an effect that happened.
        */
        IF @@TRANCOUNT > 0
        BEGIN
            THROW 50033, N'run_ledger_begin_step: call this outside a transaction.', 1;
        END;

        IF NOT EXISTS
        (
            SELECT
                1/0
            FROM dbo.run_ledger_run AS r
            WHERE r.run_key = @run_key
            AND   r.status = 'running'
        )
        BEGIN
            THROW 50032, N'run_ledger_begin_step: the run is not started, or it already ended.', 1;
        END;

        /*
        First claim: insert the row when no row has the effect key. The range lock
        makes racing callers queue, so the second one finds the first one's row.
        */
        INSERT INTO
            dbo.run_ledger_step
        (
            effect_key,
            run_key,
            step_name,
            started_at,
            stale_after_seconds
        )
        SELECT
            effect_key = @effect_key,
            run_key = @run_key,
            step_name = @step_name,
            started_at = @now,
            stale_after_seconds = @stale_after_seconds
        WHERE NOT EXISTS
        (
            SELECT
                1/0
            FROM dbo.run_ledger_step AS s WITH (UPDLOCK, HOLDLOCK)
            WHERE s.effect_key = @effect_key
        );

        IF ROWCOUNT_BIG() = 1
        BEGIN
            SELECT
                @decision = 'go',
                @attempts = 1;
        END;
        ELSE
        BEGIN
            /*
            The row exists. One statement frees it for this caller when it failed,
            or when it is stale by the limit stored with the claim and the caller
            allows a take over. One statement is atomic, so only one racing caller
            changes the row. The attempt number is set in the same statement, so a
            later take over cannot change the number this caller gets. The new
            claim keeps the stale limit of this caller.
            */
            UPDATE
                s
            SET
                s.run_key = @run_key,
                s.step_name = @step_name,
                s.started_at = @now,
                s.finished_at = NULL,
                s.status = 'started',
                s.stale_after_seconds = @stale_after_seconds,
                @attempts = s.attempts = s.attempts + 1
            FROM dbo.run_ledger_step AS s
            WHERE s.effect_key = @effect_key
            AND
            (
                s.status = 'failed'
                OR
                (
                    s.status = 'started'
                    AND @take_over_stale = 1
                    AND s.started_at < DATEADD(SECOND, 0 - s.stale_after_seconds, @now)
                )
            );

            IF ROWCOUNT_BIG() = 1
            BEGIN
                SELECT
                    @decision = 'go';
            END;
        END;

        /* The claim is held by someone else: say which kind of not-go it is */
        IF @decision IS NULL
        BEGIN
            SELECT
                @existing_status = s.status,
                @existing_started = s.started_at,
                @existing_limit = s.stale_after_seconds
            FROM dbo.run_ledger_step AS s
            WHERE s.effect_key = @effect_key;

            SELECT
                @decision =
                    CASE
                        WHEN @existing_status = 'finished'
                        THEN 'already_done'
                        WHEN @existing_started < DATEADD(SECOND, 0 - @existing_limit, @now)
                        THEN 'stale'
                        ELSE 'in_progress'
                    END;
        END;

        SELECT
            status = 'ok',
            decision = @decision,
            effect_key = s.effect_key,
            holder_run_key = s.run_key,
            holder_step_name = s.step_name,
            started_at = TODATETIMEOFFSET(s.started_at, '+00:00'),
            finished_at = TODATETIMEOFFSET(s.finished_at, '+00:00'),
            attempts = ISNULL(@attempts, s.attempts)
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = @effect_key;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
End a claim that begin_step gave this attempt, as finished or failed. Call it
after the effect is done. A failed claim is free for the next caller, so use
failed only when the effect surely did not happen. After a timeout, a lost
connection or any outcome you do not know, do not call this procedure: the claim
stays started and becomes stale, and a person or a safe-to-repeat flag decides.
A second call with the same status changes nothing. Ending a claim that this
attempt does not hold, or that ended with another status, is an error.

The holder is the run key and the attempts number that begin_step returned, in
its result row or in @attempts. A run key that took a claim twice, after a stale
take over, has two attempts, and the first attempt cannot end the claim of the
second.

Result: one row. status is ok. changed is 1 when this call ended the claim.
*/
CREATE OR ALTER PROCEDURE
    dbo.run_ledger_finish_step
(
    @run_key nvarchar(4000), /*the key that begin_step got*/
    @effect_key nvarchar(4000), /*the key that begin_step got*/
    @attempt integer, /*attempts from the begin_step result row, or @attempts: the claim of this attempt*/
    @step_status varchar(20) = 'finished' /*finished, or failed for an effect that surely did not happen*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;
    SET IMPLICIT_TRANSACTIONS OFF;

    DECLARE
        @changed bit = 0,
        @existing_run_key nvarchar(200) = NULL,
        @existing_attempts integer = NULL,
        @existing_status varchar(20) = NULL;

    BEGIN TRY
        /* Validation */
        /*
        Only the two lower-case words, compared as finish_run does (#430). The
        database collation ignores case and IN and = ignore trailing blanks, so
        'FINISHED' and 'failed ' would otherwise be stored as sent.
        */
        IF @step_status IS NULL
        OR @step_status COLLATE Latin1_General_100_BIN2 NOT IN ('finished', 'failed')
        OR @step_status LIKE '% '
        OR @attempt IS NULL
        OR NULLIF(LTRIM(RTRIM(@run_key)), N'') IS NULL
        OR NULLIF(LTRIM(RTRIM(@effect_key)), N'') IS NULL
        OR LEN(@run_key) > 200
        OR LEN(@effect_key) > 400
        BEGIN
            THROW 50040, N'run_ledger_finish_step: @run_key, @effect_key and @attempt are required, @step_status must be finished or failed.', 1;
        END;

        UPDATE
            s
        SET
            s.status = @step_status,
            s.finished_at = SYSUTCDATETIME()
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = @effect_key
        AND   s.run_key = @run_key
        AND   s.attempts = @attempt
        AND   s.status = 'started';

        IF ROWCOUNT_BIG() = 1
        BEGIN
            SELECT
                @changed = 1;
        END;
        ELSE
        BEGIN
            SELECT
                @existing_run_key = s.run_key,
                @existing_attempts = s.attempts,
                @existing_status = s.status
            FROM dbo.run_ledger_step AS s
            WHERE s.effect_key = @effect_key;

            IF @existing_status IS NULL
            BEGIN
                THROW 50041, N'run_ledger_finish_step: no claim has this effect_key.', 1;
            END;

            IF @existing_run_key <> @run_key
            OR @existing_attempts <> @attempt
            OR @existing_status <> @step_status
            BEGIN
                THROW 50042, N'run_ledger_finish_step: this attempt does not hold the claim, or it ended with another status.', 1;
            END;
        END;

        SELECT
            status = 'ok',
            changed = @changed,
            effect_key = s.effect_key,
            step_status = s.status,
            finished_at = TODATETIMEOFFSET(s.finished_at, '+00:00')
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = @effect_key;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
Read the run records for a reader outside the engine, such as an alarm. It
changes nothing. Times are UTC and carry the +00:00 offset, so a reader never
has to guess the clock. Style 121 keeps the milliseconds even when they are zero,
so a time always has the form 2026-12-05T07:00:00.000+00:00, and style 126 does not.

A run is in the result when it was scheduled for a time in the window, or when
it started in the window, whatever its schedule time. A run that was scheduled
before the window and started late, inside it, is in the window it started in. A
manual run has no schedule time, so only its start can put it in a window. Each
run comes back once, even when both of its times are in the window, and a run
that was scheduled before the window and started before it is not in the window.
The window includes its start and leaves out its end. The window comes in as
datetimeoffset values and is converted to UTC.

status is ok when the window has runs, and empty when it has none.

With @as_json = 1 the result is one column, result, that holds a JSON object:
    {"status":"ok","runs":[ ... ]}
Each element of runs has these keys:
    workflow, run_key, started_by, scheduled_for, started_at, finished_at, status,
    attempts, open_step, steps
Keys with no value are present and null. No runs is {"status":"empty","runs":[]}.
open_step is the step that started and never ended, or null.
steps is an array of the steps of the run that ended as finished, oldest first,
and [] when there is none. Each element has step_name, step_status (finished)
and finished_at. A step that a later run took over is listed under that later
run, because the step table holds the latest attempt of an effect.

With @as_json = 0 the result is one row for each run, with status in front and
the status of the run as run_status. steps is the same array as JSON text. A
window with no runs is one row with status empty and every other column NULL.

Order: scheduled_for, started_at, run_key. A run with no schedule time sorts
first, and run_key makes the order the same on every call.

Bad input is an error, never an empty result.
*/
CREATE OR ALTER PROCEDURE
    dbo.run_ledger_read_runs
(
    @workflow_name nvarchar(4000) = NULL, /*one workflow, or NULL for every workflow*/
    @window_start datetimeoffset(3), /*the start of the window, included*/
    @window_end datetimeoffset(3), /*the end of the window, not included*/
    @as_json bit = 0 /*1 returns one JSON column*/
)
AS
BEGIN
    SET NOCOUNT, XACT_ABORT ON;

    DECLARE
        @start_utc datetime2(3) = NULL,
        @end_utc datetime2(3) = NULL,
        @status varchar(20) = 'empty';

    BEGIN TRY
        /* Validation: a window the reader got wrong must not read as no runs */
        IF @window_start IS NULL
        OR @window_end IS NULL
        OR @window_start >= @window_end
        OR @as_json IS NULL
        OR LEN(@workflow_name) > 128
        BEGIN
            THROW 50050, N'run_ledger_read_runs: give @window_start before @window_end, @as_json as 0 or 1, and a @workflow_name of 128 characters at most.', 1;
        END;

        SELECT
            @start_utc = CONVERT(datetime2(3), SWITCHOFFSET(@window_start, '+00:00')),
            @end_utc = CONVERT(datetime2(3), SWITCHOFFSET(@window_end, '+00:00'));

        /* The runs of the window, with the finished steps of each run as JSON text */
        SELECT
            workflow = r.workflow_name,
            run_key = r.run_key,
            started_by = r.started_by,
            scheduled_for = REPLACE(CONVERT(varchar(23), r.scheduled_for, 121), ' ', 'T') + '+00:00',
            started_at = REPLACE(CONVERT(varchar(23), r.started_at, 121), ' ', 'T') + '+00:00',
            finished_at = REPLACE(CONVERT(varchar(23), r.finished_at, 121), ' ', 'T') + '+00:00',
            status = r.status,
            attempts = r.attempts,
            open_step =
            (
                SELECT TOP (1)
                    s.step_name
                FROM dbo.run_ledger_step AS s
                WHERE s.run_key = r.run_key
                AND   s.status = 'started'
                ORDER BY
                    s.started_at
            ),
            steps =
                ISNULL
                (
                    (
                        SELECT
                            step_name = s.step_name,
                            step_status = s.status,
                            finished_at = REPLACE(CONVERT(varchar(23), s.finished_at, 121), ' ', 'T') + '+00:00'
                        FROM dbo.run_ledger_step AS s
                        WHERE s.run_key = r.run_key
                        AND   s.status = 'finished'
                        ORDER BY
                            s.finished_at,
                            s.effect_key
                        FOR
                            JSON
                            PATH,
                            INCLUDE_NULL_VALUES
                    ),
                    N'[]'
                )
        INTO #runs
        FROM dbo.run_ledger_run AS r
        /*
        A run is read when its schedule time or its start is in the window (#28).
        A manual run has no schedule time, so only its start can match.
        */
        WHERE (r.workflow_name = @workflow_name OR @workflow_name IS NULL)
        AND
        (
            (r.scheduled_for >= @start_utc AND r.scheduled_for < @end_utc)
            OR
            (r.started_at >= @start_utc AND r.started_at < @end_utc)
        )
        OPTION (RECOMPILE);

        IF EXISTS
        (
            SELECT
                1/0
            FROM #runs AS r
        )
        BEGIN
            SELECT
                @status = 'ok';
        END;

        IF @as_json = 1
        BEGIN
            SELECT
                result =
                    (
                        SELECT
                            status = @status,
                            runs =
                                JSON_QUERY
                                (
                                    ISNULL
                                    (
                                        (
                                            SELECT
                                                r.workflow,
                                                r.run_key,
                                                r.started_by,
                                                r.scheduled_for,
                                                r.started_at,
                                                r.finished_at,
                                                r.status,
                                                r.attempts,
                                                r.open_step,
                                                steps = JSON_QUERY(r.steps)
                                            FROM #runs AS r
                                            ORDER BY
                                                r.scheduled_for,
                                                r.started_at,
                                                r.run_key
                                            FOR
                                                JSON
                                                PATH,
                                                INCLUDE_NULL_VALUES
                                        ),
                                        N'[]'
                                    )
                                )
                        FOR
                            JSON
                            PATH,
                            WITHOUT_ARRAY_WRAPPER
                    );
        END;
        ELSE
        BEGIN
            SELECT
                status = @status,
                r.workflow,
                r.run_key,
                r.started_by,
                r.scheduled_for,
                r.started_at,
                r.finished_at,
                run_status = r.status,
                r.attempts,
                r.open_step,
                r.steps
            FROM
            (
                SELECT
                    x = 1
            ) AS one
            LEFT JOIN #runs AS r
              ON @status = 'ok'
            ORDER BY
                r.scheduled_for,
                r.started_at,
                r.run_key;
        END;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
        BEGIN
            ROLLBACK;
        END;

        THROW;
    END CATCH;
END;
GO

/*
Roles. The writer role is for the engine: EXECUTE on all five procedures. The
reader role is for a check outside the engine: EXECUTE on read_runs only. The
procedures and the tables share the owner dbo, so neither role needs a table
permission. A role is created only when it is missing, and a GRANT that already
holds changes nothing, so this part is safe to run again.
*/
IF DATABASE_PRINCIPAL_ID(N'run_ledger_writer') IS NULL
BEGIN
    CREATE ROLE
        run_ledger_writer;
END;

IF DATABASE_PRINCIPAL_ID(N'run_ledger_reader') IS NULL
BEGIN
    CREATE ROLE
        run_ledger_reader;
END;

GRANT EXECUTE ON OBJECT::dbo.run_ledger_start_run TO run_ledger_writer;
GRANT EXECUTE ON OBJECT::dbo.run_ledger_finish_run TO run_ledger_writer;
GRANT EXECUTE ON OBJECT::dbo.run_ledger_begin_step TO run_ledger_writer;
GRANT EXECUTE ON OBJECT::dbo.run_ledger_finish_step TO run_ledger_writer;
GRANT EXECUTE ON OBJECT::dbo.run_ledger_read_runs TO run_ledger_writer;
GRANT EXECUTE ON OBJECT::dbo.run_ledger_read_runs TO run_ledger_reader;
GO
