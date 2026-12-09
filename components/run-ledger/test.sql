/*
Test for run-ledger. Run it after install.sql, in the database named
AgentWorkflowsLab. It refuses to run in any other database, because it deletes
the rows of the workflow named test-ledger and creates rows of its own.

Cases 1 to 18 are one batch, and cases 19 and 21 run install.sql again, so they need
their own batches (see case 19). Case 21 prints four errors (547) and two (50060) on purpose, from the
runs of install.sql that cannot add or enable the new CHECK or that stop on a CHECK that is not a status CHECK. It stops at the first wrong result: every check raises an
error (number 51000 or more) that names the case. With sqlcmd -b the exit code
is not 0. The last line it prints is ALL CASES PASSED. If that line is missing,
the test failed.

Every check is safe for NULL. A value is read with a scalar subquery, so a
procedure that returned no row leaves NULL, and every comparison turns NULL into
a value that fails the check. A missing row is a failure, never a pass.

begin_step cannot be called with INSERT ... EXECUTE, because that runs it inside
a transaction and it refuses to run there. This script reads its decision and its
attempt number from the OUTPUT parameters, and gives the attempt number to
finish_step, as a T-SQL caller does. The result row of begin_step is read by
test_race.py.

It deletes its rows again after the last case, and it drops the two users that
the role case makes.

The race between two sessions is in test_race.py, because one session cannot
race itself. This script covers the constraint that the race relies on.
*/

SET NOCOUNT, XACT_ABORT ON;

IF DB_NAME() <> N'AgentWorkflowsLab'
BEGIN
    THROW 51001, N'test.sql runs only in a database named AgentWorkflowsLab.', 1;
END;

IF OBJECT_ID(N'dbo.run_ledger_begin_step', N'P') IS NULL
BEGIN
    THROW 51002, N'run-ledger is not installed. Run install.sql first.', 1;
END;

/* Start clean: remove what an earlier run of this test left */
DELETE
    s
FROM dbo.run_ledger_step AS s
JOIN dbo.run_ledger_run AS r
  ON r.run_key = s.run_key
WHERE r.workflow_name = N'test-ledger';

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.workflow_name = N'test-ledger';

IF DATABASE_PRINCIPAL_ID(N'run_ledger_test_writer') IS NOT NULL
BEGIN
    DROP USER run_ledger_test_writer;
END;

IF DATABASE_PRINCIPAL_ID(N'run_ledger_test_reader') IS NOT NULL
BEGIN
    DROP USER run_ledger_test_reader;
END;

/* One table for each result shape, filled with INSERT ... EXECUTE */
CREATE TABLE
    #t_start
(
    status varchar(20) NULL,
    decision varchar(20) NULL,
    run_key nvarchar(200) NULL,
    workflow_name sysname NULL,
    scheduled_for datetimeoffset(3) NULL,
    started_at datetimeoffset(3) NULL,
    run_status varchar(20) NULL,
    attempts integer NULL,
    started_by varchar(20) NULL
);

CREATE TABLE
    #t_finish_run
(
    status varchar(20) NULL,
    changed bit NULL,
    run_key nvarchar(200) NULL,
    run_status varchar(20) NULL,
    finished_at datetimeoffset(3) NULL
);

CREATE TABLE
    #t_finish_step
(
    status varchar(20) NULL,
    changed bit NULL,
    effect_key nvarchar(400) NULL,
    step_status varchar(20) NULL,
    finished_at datetimeoffset(3) NULL
);

CREATE TABLE
    #t_json
(
    result nvarchar(max) NULL
);

CREATE TABLE
    #t_rows
(
    status varchar(20) NULL,
    workflow sysname NULL,
    run_key nvarchar(200) NULL,
    started_by varchar(20) NULL,
    scheduled_for varchar(40) NULL,
    started_at varchar(40) NULL,
    finished_at varchar(40) NULL,
    run_status varchar(20) NULL,
    attempts integer NULL,
    open_step sysname NULL,
    steps nvarchar(max) NULL
);

/* The time columns that the procedures describe, for the case on result types */
CREATE TABLE
    #t_described
(
    proc_name sysname NOT NULL,
    column_name sysname NOT NULL,
    type_name nvarchar(128) NULL
);

/* The effects that the simulated steps really did. A retry must not add a row */
CREATE TABLE
    #t_effects
(
    effect_key nvarchar(400) NOT NULL,
    done_by_run nvarchar(200) NOT NULL
);

DECLARE
    @err integer = NULL,
    @decision varchar(20) = NULL,
    @changed bit = NULL,
    @status varchar(20) = NULL,
    @attempts integer = NULL,
    @pass integer = 0,
    @first_attempt integer = NULL,
    @open_transactions integer = NULL,
    @options integer = NULL,
    @count bigint = NULL,
    @text nvarchar(max) = NULL,
    @started_first datetimeoffset(3) = NULL,
    @started_again datetimeoffset(3) = NULL,
    @this_run nvarchar(200) = NULL,
    @key_400 nvarchar(400) = REPLICATE(N'e', 400),
    @key_401 nvarchar(4000) = REPLICATE(N'e', 401),
    @run_201 nvarchar(4000) = REPLICATE(N'r', 201);

/*
Case 1: start_run makes a run, and a second call with the same key changes nothing
*/
INSERT
    #t_start
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-1',
    @scheduled_for = '20010102 07:00:00 +00:00';

SELECT
    @status =
    (
        SELECT
            t.status
        FROM #t_start AS t
    ),
    @decision =
    (
        SELECT
            t.decision
        FROM #t_start AS t
    ),
    @started_first =
    (
        SELECT
            t.started_at
        FROM #t_start AS t
    );

IF ISNULL(@status, '') <> 'ok'
OR ISNULL(@decision, '') <> 'started'
OR @started_first IS NULL
BEGIN
    THROW 51010, N'case 1: a new run did not return ok and started.', 1;
END;

TRUNCATE TABLE #t_start;

INSERT
    #t_start
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-1',
    @scheduled_for = '20010102 07:00:00 +00:00';

SELECT
    @decision =
    (
        SELECT
            t.decision
        FROM #t_start AS t
    ),
    @started_again =
    (
        SELECT
            t.started_at
        FROM #t_start AS t
    ),
    @attempts =
    (
        SELECT
            t.attempts
        FROM #t_start AS t
    ),
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM dbo.run_ledger_run AS r
        WHERE r.run_key = N'test-run-1'
    );

IF ISNULL(@decision, '') <> 'resumed'
OR @started_again IS NULL
OR @started_again <> @started_first
OR ISNULL(@attempts, 0) <> 1
OR ISNULL(@count, 0) <> 1
BEGIN
    THROW 51011, N'case 1: a second start_run changed the run.', 1;
END;

RAISERROR(N'PASS case 1: start_run is safe to repeat', 0, 1) WITH NOWAIT;

/*
Case 2: the same run key under another workflow is an error
*/
SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger-other',
        @run_key = N'test-run-1';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50011
BEGIN
    THROW 51020, N'case 2: a run key of another workflow was accepted.', 1;
END;

RAISERROR(N'PASS case 2: a run key cannot move to another workflow', 0, 1) WITH NOWAIT;

/*
Case 3: a retried step skips its effect.
The simulated engine runs the same step twice with the same effect key, the
second time in a new run, as a retry after a crash would. The effect, a row in
#t_effects, must happen once.
*/
WHILE @pass < 2
BEGIN
    SELECT
        @pass += 1;

    SELECT
        @this_run = N'test-run-3-attempt-' + CONVERT(nvarchar(10), @pass);

    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger',
        @run_key = @this_run,
        @scheduled_for = '20010103 07:00:00 +00:00';

    EXECUTE dbo.run_ledger_begin_step
        @run_key = @this_run,
        @step_name = N'send-report',
        @effect_key = N'test-effect-3',
        @decision = @decision OUTPUT,
        @attempts = @attempts OUTPUT;

    IF @pass = 1
    AND
    (
        ISNULL(@decision, '') <> 'go'
        OR
        ISNULL(@attempts, 0) <> 1
    )
    BEGIN
        THROW 51030, N'case 3: the first attempt did not get go.', 1;
    END;

    IF @pass = 2
    AND
    (
        ISNULL(@decision, '') <> 'already_done'
        OR
        @attempts IS NOT NULL
    )
    BEGIN
        THROW 51031, N'case 3: the retry did not get already_done with no attempt number.', 1;
    END;

    IF @decision = 'go'
    BEGIN
        INSERT
            #t_effects
        WITH
            (TABLOCK)
        (
            effect_key,
            done_by_run
        )
        VALUES
        (
            N'test-effect-3',
            @this_run
        );

        EXECUTE dbo.run_ledger_finish_step
            @run_key = @this_run,
            @effect_key = N'test-effect-3',
            @attempt = @attempts;
    END;

    EXECUTE dbo.run_ledger_finish_run
        @run_key = @this_run;
END;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_effects AS e
        WHERE e.effect_key = N'test-effect-3'
    );

IF ISNULL(@count, 0) <> 1
BEGIN
    THROW 51032, N'case 3: the effect happened more than once.', 1;
END;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_step AS s
    WHERE s.effect_key = N'test-effect-3'
    AND   s.run_key = N'test-run-3-attempt-1'
    AND   s.status = 'finished'
    AND   s.attempts = 1
)
BEGIN
    THROW 51033, N'case 3: the claim does not name the run that did the effect.', 1;
END;

RAISERROR(N'PASS case 3: a retried step skips its effect', 0, 1) WITH NOWAIT;

/*
Case 4: a step that was killed after its effect and before finish_step.
The claim stays started. A retry must not get go, because the effect may have
happened. It gets in_progress, then stale after the claim is old. A caller that
allows a take over gets go, and the attempts count goes up.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-4',
    @scheduled_for = '20010104 07:00:00 +00:00';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@attempts, 0) <> 1
BEGIN
    THROW 51039, N'case 4: the first call did not get go.', 1;
END;

/* The engine killed the step here: finish_step is never called */
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @decision = @decision OUTPUT;

IF ISNULL(@decision, '') <> 'in_progress'
BEGIN
    THROW 51040, N'case 4: a fresh unfinished claim did not return in_progress.', 1;
END;

UPDATE
    s
SET
    s.started_at = DATEADD(HOUR, -2, SYSUTCDATETIME())
FROM dbo.run_ledger_step AS s
WHERE s.effect_key = N'test-effect-4';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @decision = @decision OUTPUT;

IF ISNULL(@decision, '') <> 'stale'
BEGIN
    THROW 51041, N'case 4: an old unfinished claim did not return stale.', 1;
END;

/* A longer limit from the caller does not change the limit stored with the claim */
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @stale_after_seconds = 86400,
    @decision = @decision OUTPUT;

IF ISNULL(@decision, '') <> 'stale'
BEGIN
    THROW 51042, N'case 4: a longer limit from the caller changed the stored stale limit of the claim.', 1;
END;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @take_over_stale = 1,
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @count =
    (
        SELECT
            s.attempts
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-4'
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@attempts, 0) <> 2
OR ISNULL(@count, 0) <> 2
BEGIN
    THROW 51043, N'case 4: a take over of a stale claim did not return go with attempts 2.', 1;
END;

/* The take over made the claim fresh: a third caller must wait */
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = N'test-effect-4',
    @take_over_stale = 1,
    @decision = @decision OUTPUT;

IF ISNULL(@decision, '') <> 'in_progress'
BEGIN
    THROW 51044, N'case 4: a taken over claim gave go to a second caller.', 1;
END;

RAISERROR(N'PASS case 4: a killed step is never retried without a person or a safe-to-repeat flag', 0, 1) WITH NOWAIT;

/*
Case 4b: the stale limit belongs to the claim, not to the caller that asks.
A claim that was taken with the default limit is two minutes old. A caller that
passes a limit of 60 seconds and allows a take over must not get it, because it
would run an effect that may still be running. The other way round, a claim that
was taken with a 60 second limit goes stale for a caller that passes the default,
and the caller that takes it over stores its own limit.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-4b';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4b',
    @step_name = N'long-effect',
    @effect_key = N'test-effect-4b-default',
    @decision = @decision OUTPUT;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4b',
    @step_name = N'short-effect',
    @effect_key = N'test-effect-4b-short',
    @stale_after_seconds = 60,
    @decision = @decision OUTPUT;

UPDATE
    s
SET
    s.started_at = DATEADD(MINUTE, -2, SYSUTCDATETIME())
FROM dbo.run_ledger_step AS s
WHERE s.effect_key IN (N'test-effect-4b-default', N'test-effect-4b-short');

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4b',
    @step_name = N'long-effect',
    @effect_key = N'test-effect-4b-default',
    @stale_after_seconds = 60,
    @take_over_stale = 1,
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @count =
    (
        SELECT
            s.attempts
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-4b-default'
    );

IF ISNULL(@decision, '') <> 'in_progress'
OR @attempts IS NOT NULL
OR ISNULL(@count, 0) <> 1
BEGIN
    THROW 51045, N'case 4b: a caller shortened the stale limit of a claim that someone else holds.', 1;
END;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4b',
    @step_name = N'short-effect',
    @effect_key = N'test-effect-4b-short',
    @take_over_stale = 1,
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @count =
    (
        SELECT
            s.stale_after_seconds
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-4b-short'
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@attempts, 0) <> 2
OR ISNULL(@count, 0) <> 3600
BEGIN
    THROW 51046, N'case 4b: a claim with a 60 second limit was not stale after two minutes, or the take over did not store its own limit.', 1;
END;

RAISERROR(N'PASS case 4b: the stale limit is stored with the claim', 0, 1) WITH NOWAIT;

/*
Case 5: a failed claim is free, and the next caller gets go
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-5',
    @scheduled_for = '20010105 07:00:00 +00:00';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-5',
    @step_name = N'send-report',
    @effect_key = N'test-effect-5',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-5',
    @effect_key = N'test-effect-5',
    @attempt = @attempts,
    @step_status = 'failed';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-5',
    @step_name = N'send-report',
    @effect_key = N'test-effect-5',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@attempts, 0) <> 2
BEGIN
    THROW 51050, N'case 5: a failed claim was not free.', 1;
END;

RAISERROR(N'PASS case 5: a failed step may be tried again', 0, 1) WITH NOWAIT;

/*
Case 6: finish_step is safe to repeat, and refuses an attempt that does not hold
the claim. The claim of test-effect-5 is held by test-run-5, attempt 2.
*/
TRUNCATE TABLE #t_finish_step;

INSERT
    #t_finish_step
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-5',
    @effect_key = N'test-effect-5',
    @attempt = 2;

SELECT
    @status =
    (
        SELECT
            t.status
        FROM #t_finish_step AS t
    ),
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_step AS t
    );

IF ISNULL(@status, '') <> 'ok'
OR ISNULL(@changed, 0) <> 1
BEGIN
    THROW 51059, N'case 6: finish_step did not end the claim.', 1;
END;

TRUNCATE TABLE #t_finish_step;

INSERT
    #t_finish_step
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-5',
    @effect_key = N'test-effect-5',
    @attempt = 2;

SELECT
    @status =
    (
        SELECT
            t.status
        FROM #t_finish_step AS t
    ),
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_step AS t
    );

IF ISNULL(@status, '') <> 'ok'
OR ISNULL(@changed, 1) <> 0
BEGIN
    THROW 51060, N'case 6: a second finish_step changed the claim or returned no row.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-5',
        @effect_key = N'test-effect-5',
        @attempt = 2,
        @step_status = 'failed';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50042
BEGIN
    THROW 51061, N'case 6: a finished claim was changed to failed.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-1',
        @effect_key = N'test-effect-5',
        @attempt = 2;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50042
BEGIN
    THROW 51062, N'case 6: a run that does not hold the claim ended it.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-5',
        @effect_key = N'test-effect-5',
        @attempt = 1;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50042
BEGIN
    THROW 51063, N'case 6: an old attempt ended the claim.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-5',
        @effect_key = N'test-effect-no-such',
        @attempt = 1;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50041
BEGIN
    THROW 51064, N'case 6: a claim that does not exist was ended.', 1;
END;

/* finish_step checks its input: NULL and blank are errors, never ok */
SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = NULL,
        @effect_key = N'test-effect-5',
        @attempt = 2;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50040
BEGIN
    THROW 51065, N'case 6: finish_step accepted a NULL run key.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-5',
        @effect_key = N'   ',
        @attempt = 2;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50040
BEGIN
    THROW 51066, N'case 6: finish_step accepted a blank effect key.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-5',
        @effect_key = N'test-effect-5',
        @attempt = NULL;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50040
BEGIN
    THROW 51067, N'case 6: finish_step accepted a NULL attempt.', 1;
END;

RAISERROR(N'PASS case 6: finish_step is safe to repeat and checks the holder and its input', 0, 1) WITH NOWAIT;

/*
Case 7: the table itself allows one claim for an effect key.
This is the backstop under the race: whatever the procedure does, a second row
for the same effect key cannot exist.
*/
SELECT
    @err = NULL;

BEGIN TRY
    INSERT INTO
        dbo.run_ledger_step
    (
        effect_key,
        run_key,
        step_name
    )
    VALUES
    (
        N'test-effect-5',
        N'test-run-5',
        N'send-report'
    );
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 2627
BEGIN
    THROW 51070, N'case 7: the table accepted a second row for one effect key.', 1;
END;

RAISERROR(N'PASS case 7: the primary key allows one claim for an effect key', 0, 1) WITH NOWAIT;

/*
Case 8: finish_run. It is safe to repeat, it refuses a changed status, it refuses
success with a step still started (50022), a run that ended refuses another
status on its own (50023), and a failed run can be started again.
*/
SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-4';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50022
BEGIN
    THROW 51080, N'case 8: a run with a started step ended as succeeded.', 1;
END;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-4'
    AND   r.status = 'running'
)
BEGIN
    THROW 51084, N'case 8: the refused finish_run changed the run.', 1;
END;

INSERT
    #t_finish_run
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-4',
    @run_status = 'failed';

TRUNCATE TABLE #t_finish_run;

INSERT
    #t_finish_run
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-4',
    @run_status = 'failed';

SELECT
    @status =
    (
        SELECT
            t.status
        FROM #t_finish_run AS t
    ),
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_run AS t
    );

IF ISNULL(@status, '') <> 'ok'
OR ISNULL(@changed, 1) <> 0
BEGIN
    THROW 51081, N'case 8: a second finish_run changed the run or returned no row.', 1;
END;

/* A run with no started step: the first finish_run is the only one that changes it */
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-8';

EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-8',
    @run_status = 'failed';

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-8',
        @run_status = 'succeeded';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50023
BEGIN
    THROW 51082, N'case 8: a failed run ended again as succeeded, or raised another error than 50023.', 1;
END;

TRUNCATE TABLE #t_start;

INSERT
    #t_start
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-4';

SELECT
    @decision =
    (
        SELECT
            t.decision
        FROM #t_start AS t
    ),
    @attempts =
    (
        SELECT
            t.attempts
        FROM #t_start AS t
    );

IF ISNULL(@decision, '') <> 'restarted'
OR ISNULL(@attempts, 0) <> 2
BEGIN
    THROW 51083, N'case 8: a failed run was not opened again.', 1;
END;

RAISERROR(N'PASS case 8: finish_run and a restart of a failed run', 0, 1) WITH NOWAIT;

/*
Case 9: a step cannot begin in a run that is unknown or already ended, bad input
is an error, never a go, and a key longer than its column is an error and not cut
short.
*/
SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-3-attempt-1',
        @step_name = N'send-report',
        @effect_key = N'test-effect-9';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50032
BEGIN
    THROW 51090, N'case 9: a step began in a run that already ended.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-no-such-run',
        @step_name = N'send-report',
        @effect_key = N'test-effect-9';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50032
BEGIN
    THROW 51091, N'case 9: a step began in an unknown run.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-4',
        @step_name = N'send-report',
        @effect_key = NULL;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50030
BEGIN
    THROW 51092, N'case 9: a NULL effect key was accepted.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-4',
        @step_name = N'send-report',
        @effect_key = @key_401;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50030
BEGIN
    THROW 51093, N'case 9: an effect key of 401 characters was accepted.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_begin_step
        @run_key = @run_201,
        @step_name = N'send-report',
        @effect_key = N'test-effect-9';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50030
BEGIN
    THROW 51094, N'case 9: a run key of 201 characters was accepted.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger',
        @run_key = @run_201;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50010
BEGIN
    THROW 51095, N'case 9: start_run accepted a run key of 201 characters.', 1;
END;

/* A key of exactly 400 characters is kept whole, with no cut */
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-4',
    @step_name = N'send-report',
    @effect_key = @key_400,
    @decision = @decision OUTPUT;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = @key_400
        AND   LEN(s.effect_key) = 400
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@count, 0) <> 1
BEGIN
    THROW 51096, N'case 9: an effect key of 400 characters was not kept whole.', 1;
END;

RAISERROR(N'PASS case 9: bad input is an error, never go', 0, 1) WITH NOWAIT;

/*
Case 10: read_runs, for a reader outside the engine. The result is an object
with status and runs. Times carry +00:00 in one exact form, keys with no value are
present as null, the step that never ended is named, and a window with no runs is
status empty with the array [] while a bad window is an error.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-10',
    @scheduled_for = '20010110 07:00:00 +00:00';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-10',
    @step_name = N'agent-step',
    @effect_key = N'test-effect-10',
    @decision = @decision OUTPUT;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010110 00:00:00 +00:00',
    @window_end = '20010111 00:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISJSON(@text) <> 1
OR ISNULL(JSON_VALUE(@text, '$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-10'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].workflow'), N'') <> N'test-ledger'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].status'), N'') <> N'running'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].open_step'), N'') <> N'agent-step'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].scheduled_for'), N'') <> N'2001-01-10T07:00:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].started_at'), N'') NOT LIKE N'____-__-__T__:__:__.___+00:00'
OR JSON_VALUE(@text, '$.runs[1].run_key') IS NOT NULL
OR
(
    SELECT
        COUNT_BIG(*)
    FROM OPENJSON(@text, '$.runs[0]') AS o
    WHERE o.[key] = N'finished_at'
) <> 1
BEGIN
    THROW 51100, N'case 10: the JSON of an unfinished run is wrong.', 1;
END;

TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010601 00:00:00 +00:00',
    @window_end = '20010602 00:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(@text, N'') <> N'{"status":"empty","runs":[]}'
BEGIN
    THROW 51101, N'case 10: a window with no runs was not status empty with the array [].', 1;
END;

/* The row form has a status word too: ok on each row, and one empty row for no runs */
INSERT
    #t_rows
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010110 00:00:00 +00:00',
    @window_end = '20010111 00:00:00 +00:00';

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_rows AS t
    ),
    @status =
    (
        SELECT
            t.status
        FROM #t_rows AS t
    ),
    @text =
    (
        SELECT
            t.run_key
        FROM #t_rows AS t
    );

IF ISNULL(@count, 0) <> 1
OR ISNULL(@status, '') <> 'ok'
OR ISNULL(@text, N'') <> N'test-run-10'
BEGIN
    THROW 51103, N'case 10: the row form of a window with a run is wrong.', 1;
END;

TRUNCATE TABLE #t_rows;

INSERT
    #t_rows
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010601 00:00:00 +00:00',
    @window_end = '20010602 00:00:00 +00:00';

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_rows AS t
    ),
    @status =
    (
        SELECT
            t.status
        FROM #t_rows AS t
    ),
    @text =
    (
        SELECT
            t.run_key
        FROM #t_rows AS t
    );

IF ISNULL(@count, 0) <> 1
OR ISNULL(@status, '') <> 'empty'
OR @text IS NOT NULL
BEGIN
    THROW 51104, N'case 10: the row form of a window with no runs was not one empty row.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_read_runs
        @workflow_name = N'test-ledger',
        @window_start = '20010602 00:00:00 +00:00',
        @window_end = '20010601 00:00:00 +00:00',
        @as_json = 1;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50050
BEGIN
    THROW 51102, N'case 10: a backwards window was accepted.', 1;
END;

RAISERROR(N'PASS case 10: read_runs gives a reader a status word, the runs with offsets and the open step', 0, 1) WITH NOWAIT;

/*
Case 11: begin_step inside a transaction is refused with 50033, and it leaves no
claim. A crash before the commit would have lost the claim.
*/
SELECT
    @err = NULL;

BEGIN TRY
    BEGIN TRANSACTION;

    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-10',
        @step_name = N'send-report',
        @effect_key = N'test-effect-11';

    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();

    IF @@TRANCOUNT > 0
    BEGIN
        ROLLBACK TRANSACTION;
    END;
END CATCH;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-11'
    );

IF ISNULL(@err, 0) <> 50033
OR ISNULL(@count, 1) <> 0
BEGIN
    THROW 51110, N'case 11: begin_step ran inside a transaction.', 1;
END;

RAISERROR(N'PASS case 11: begin_step refuses to run inside a transaction', 0, 1) WITH NOWAIT;

/*
Case 11b: a session with IMPLICIT_TRANSACTIONS ON and no open transaction, as a
driver with autocommit off has. begin_step turns the setting off for its own
statements, so the claim commits on its own. The caller rolls back, as a process
that dies before its commit would, and the claim is still there. The setting is
back on when the procedure returns.
*/
SET IMPLICIT_TRANSACTIONS ON;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-10',
    @step_name = N'send-report',
    @effect_key = N'test-effect-11b',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @open_transactions = @@TRANCOUNT,
    @options = @@OPTIONS;

IF @@TRANCOUNT > 0
BEGIN
    ROLLBACK TRANSACTION;
END;

SET IMPLICIT_TRANSACTIONS OFF;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-11b'
        AND   s.status = 'started'
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@attempts, 0) <> 1
OR ISNULL(@open_transactions, 1) <> 0
OR (ISNULL(@options, 0) & 2) <> 2
OR ISNULL(@count, 0) <> 1
BEGIN
    THROW 51111, N'case 11b: a claim made under IMPLICIT_TRANSACTIONS ON was lost on a rollback, or the setting was not restored.', 1;
END;

/*
The same for finish_step: the end of a claim commits on its own, so a rollback
by the caller cannot bring the claim back to started.
*/
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-10',
    @step_name = N'send-report',
    @effect_key = N'test-effect-11c',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SET IMPLICIT_TRANSACTIONS ON;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-10',
    @effect_key = N'test-effect-11c',
    @attempt = @attempts;

SELECT
    @open_transactions = @@TRANCOUNT,
    @options = @@OPTIONS;

IF @@TRANCOUNT > 0
BEGIN
    ROLLBACK TRANSACTION;
END;

SET IMPLICIT_TRANSACTIONS OFF;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-11c'
        AND   s.status = 'finished'
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@open_transactions, 1) <> 0
OR (ISNULL(@options, 0) & 2) <> 2
OR ISNULL(@count, 0) <> 1
BEGIN
    THROW 51112, N'case 11b: the end of a claim made under IMPLICIT_TRANSACTIONS ON was lost on a rollback.', 1;
END;

RAISERROR(N'PASS case 11b: a claim and its end commit on their own under IMPLICIT_TRANSACTIONS ON', 0, 1) WITH NOWAIT;

/*
Case 12: an old attempt cannot end the claim of a new one. One run key takes a
claim, the claim goes stale, the same run key takes it over, and then the first
attempt calls finish_step with its own attempts number.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-12';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-12',
    @step_name = N'send-report',
    @effect_key = N'test-effect-12',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @first_attempt = @attempts;

UPDATE
    s
SET
    s.started_at = DATEADD(HOUR, -2, SYSUTCDATETIME())
FROM dbo.run_ledger_step AS s
WHERE s.effect_key = N'test-effect-12';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-12',
    @step_name = N'send-report',
    @effect_key = N'test-effect-12',
    @take_over_stale = 1,
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-12',
        @effect_key = N'test-effect-12',
        @attempt = @first_attempt,
        @step_status = 'failed';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

SELECT
    @status =
    (
        SELECT
            s.status
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-12'
    ),
    @count =
    (
        SELECT
            s.attempts
        FROM dbo.run_ledger_step AS s
        WHERE s.effect_key = N'test-effect-12'
    );

IF ISNULL(@decision, '') <> 'go'
OR ISNULL(@err, 0) <> 50042
OR ISNULL(@status, '') <> 'started'
OR ISNULL(@attempts, 0) <> 2
OR ISNULL(@count, 0) <> 2
OR ISNULL(@first_attempt, 0) <> 1
BEGIN
    THROW 51120, N'case 12: an old attempt ended the claim of the new attempt.', 1;
END;

TRUNCATE TABLE #t_finish_step;

INSERT
    #t_finish_step
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-12',
    @effect_key = N'test-effect-12',
    @attempt = @attempts;

SELECT
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_step AS t
    );

IF ISNULL(@changed, 0) <> 1
BEGIN
    THROW 51121, N'case 12: the new attempt could not end its own claim.', 1;
END;

RAISERROR(N'PASS case 12: finish_step checks the attempt that holds the claim', 0, 1) WITH NOWAIT;

/*
Case 13: read_runs window edges, time zones and order.
The window includes its start and leaves out its end. A run that was scheduled
with a +02:00 offset is stored as UTC. A manual run, with no schedule time, is
found by started_at and sorts first. Two runs with the same times sort by run_key.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-start',
    @scheduled_for = '20010201 00:00:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-end',
    @scheduled_for = '20010202 00:00:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-offset',
    @scheduled_for = '20010201 14:00:00 +02:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-b',
    @scheduled_for = '20010201 18:00:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-a',
    @scheduled_for = '20010201 18:00:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-13-manual',
    @started_by = 'manual';

UPDATE
    r
SET
    r.started_at = '20010201 06:00:00'
FROM dbo.run_ledger_run AS r
WHERE r.run_key IN (N'test-run-13-manual', N'test-run-13-a', N'test-run-13-b');

TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010201 02:00:00 +02:00',
    @window_end = '20010202 02:00:00 +02:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-13-manual'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].scheduled_for'), N'x') <> N'x'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].run_key'), N'') <> N'test-run-13-start'
OR ISNULL(JSON_VALUE(@text, '$.runs[2].run_key'), N'') <> N'test-run-13-offset'
OR ISNULL(JSON_VALUE(@text, '$.runs[2].scheduled_for'), N'') <> N'2001-02-01T12:00:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[3].run_key'), N'') <> N'test-run-13-a'
OR ISNULL(JSON_VALUE(@text, '$.runs[4].run_key'), N'') <> N'test-run-13-b'
OR JSON_VALUE(@text, '$.runs[5].run_key') IS NOT NULL
BEGIN
    THROW 51130, N'case 13: the window edges, the offset or the order of read_runs are wrong.', 1;
END;

RAISERROR(N'PASS case 13: read_runs window edges, offsets and order', 0, 1) WITH NOWAIT;

/*
Case 14: the two roles. A user without a login stands in for the engine and for a
reader. The writer runs a whole run and reads it back. The reader reads the JSON,
and gets error 229 (no permission) on start_run and on a direct SELECT of the
run table. Each impersonation ends with REVERT, whatever happened inside it.
*/
CREATE USER
    run_ledger_test_writer
WITHOUT LOGIN;

CREATE USER
    run_ledger_test_reader
WITHOUT LOGIN;

ALTER ROLE run_ledger_writer ADD MEMBER run_ledger_test_writer;
ALTER ROLE run_ledger_reader ADD MEMBER run_ledger_test_reader;

SELECT
    @err = NULL,
    @decision = NULL,
    @attempts = NULL;

TRUNCATE TABLE #t_json;

EXECUTE AS USER = N'run_ledger_test_writer';

BEGIN TRY
    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger',
        @run_key = N'test-run-14',
        @scheduled_for = '20010114 07:00:00 +00:00';

    EXECUTE dbo.run_ledger_begin_step
        @run_key = N'test-run-14',
        @step_name = N'send-report',
        @effect_key = N'test-effect-14',
        @decision = @decision OUTPUT,
        @attempts = @attempts OUTPUT;

    EXECUTE dbo.run_ledger_finish_step
        @run_key = N'test-run-14',
        @effect_key = N'test-effect-14',
        @attempt = @attempts;

    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-14';

    INSERT
        #t_json
    WITH
        (TABLOCK)
    EXECUTE dbo.run_ledger_read_runs
        @workflow_name = N'test-ledger',
        @window_start = '20010114 00:00:00 +00:00',
        @window_end = '20010115 00:00:00 +00:00',
        @as_json = 1;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

REVERT;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF @err IS NOT NULL
OR ISNULL(@decision, '') <> 'go'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-14'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].status'), N'') <> N'succeeded'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[0].step_name'), N'') <> N'send-report'
BEGIN
    THROW 51140, N'case 14: a user in run_ledger_writer could not run a whole run, or read it back.', 1;
END;

SELECT
    @err = NULL;

TRUNCATE TABLE #t_json;

EXECUTE AS USER = N'run_ledger_test_reader';

BEGIN TRY
    INSERT
        #t_json
    WITH
        (TABLOCK)
    EXECUTE dbo.run_ledger_read_runs
        @workflow_name = N'test-ledger',
        @window_start = '20010114 00:00:00 +00:00',
        @window_end = '20010115 00:00:00 +00:00',
        @as_json = 1;
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

REVERT;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF @err IS NOT NULL
OR ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-14'
BEGIN
    THROW 51141, N'case 14: a user in run_ledger_reader could not read the runs.', 1;
END;

SELECT
    @err = NULL;

EXECUTE AS USER = N'run_ledger_test_reader';

BEGIN TRY
    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger',
        @run_key = N'test-run-14-denied';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

REVERT;

IF ISNULL(@err, 0) <> 229
OR EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-14-denied'
)
BEGIN
    THROW 51142, N'case 14: a user in run_ledger_reader was not refused (229) on start_run.', 1;
END;

SELECT
    @err = NULL;

EXECUTE AS USER = N'run_ledger_test_reader';

BEGIN TRY
    SELECT
        @count =
        (
            SELECT
                COUNT_BIG(*)
            FROM dbo.run_ledger_run AS r
        );
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

REVERT;

IF ISNULL(@err, 0) <> 229
BEGIN
    THROW 51143, N'case 14: a user in run_ledger_reader was not refused (229) on a direct SELECT of the run table.', 1;
END;

DROP USER run_ledger_test_writer;
DROP USER run_ledger_test_reader;

RAISERROR(N'PASS case 14: run_ledger_writer runs a whole run, run_ledger_reader only reads', 0, 1) WITH NOWAIT;

/*
Case 15: read_runs returns started_by and the finished steps of each run. A run
starts with started_by retry. Two steps finish out of order, one step failed and
one is still started: steps lists only the finished ones, oldest first, and
open_step names the started one. A run with no finished step has steps [].
A started_by that is not schedule, manual or retry is an error, and so is a row
with such a value in the table. The default is schedule.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-15',
    @scheduled_for = '20010115 07:00:00 +00:00',
    @started_by = 'retry';

TRUNCATE TABLE #t_start;

INSERT
    #t_start
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-15b',
    @scheduled_for = '20010115 08:00:00 +00:00';

SELECT
    @text =
    (
        SELECT
            t.started_by
        FROM #t_start AS t
    );

IF ISNULL(@text, N'') <> N'schedule'
BEGIN
    THROW 51150, N'case 15: start_run did not default started_by to schedule.', 1;
END;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-15',
    @step_name = N'build-report',
    @effect_key = N'test-effect-15-build',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-15',
    @effect_key = N'test-effect-15-build',
    @attempt = @attempts;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-15',
    @step_name = N'collect',
    @effect_key = N'test-effect-15-collect',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-15',
    @effect_key = N'test-effect-15-collect',
    @attempt = @attempts;

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-15',
    @step_name = N'send-report',
    @effect_key = N'test-effect-15-send',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-15',
    @effect_key = N'test-effect-15-send',
    @attempt = @attempts,
    @step_status = 'failed';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-15',
    @step_name = N'archive',
    @effect_key = N'test-effect-15-archive',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

/* collect finished first, although build-report began first */
UPDATE
    s
SET
    s.finished_at =
        CASE
            WHEN s.effect_key = N'test-effect-15-build'
            THEN '20010115 07:05:00'
            ELSE '20010115 07:01:00'
        END
FROM dbo.run_ledger_step AS s
WHERE s.effect_key IN (N'test-effect-15-build', N'test-effect-15-collect');

TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010115 00:00:00 +00:00',
    @window_end = '20010116 00:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-15'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].started_by'), N'') <> N'retry'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].open_step'), N'') <> N'archive'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[0].step_name'), N'') <> N'collect'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[0].step_status'), N'') <> N'finished'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[0].finished_at'), N'') <> N'2001-01-15T07:01:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[1].step_name'), N'') <> N'build-report'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].steps[1].finished_at'), N'') <> N'2001-01-15T07:05:00.000+00:00'
OR JSON_VALUE(@text, '$.runs[0].steps[2].step_name') IS NOT NULL
OR ISNULL(JSON_VALUE(@text, '$.runs[1].run_key'), N'') <> N'test-run-15b'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].started_by'), N'') <> N'schedule'
OR ISNULL(JSON_QUERY(@text, '$.runs[1].steps'), N'') <> N'[]'
BEGIN
    THROW 51151, N'case 15: the JSON of read_runs has no started_by, or its finished steps are wrong.', 1;
END;

/* The row form has the same two values */
TRUNCATE TABLE #t_rows;

INSERT
    #t_rows
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010115 00:00:00 +00:00',
    @window_end = '20010116 00:00:00 +00:00';

SELECT
    @text =
    (
        SELECT
            t.started_by
        FROM #t_rows AS t
        WHERE t.run_key = N'test-run-15'
    ),
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_rows AS t
        CROSS APPLY OPENJSON(t.steps) AS o
        WHERE t.run_key = N'test-run-15'
    );

IF ISNULL(@text, N'') <> N'retry'
OR ISNULL(@count, 0) <> 2
BEGIN
    THROW 51152, N'case 15: the row form of read_runs has no started_by or no steps.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_start_run
        @workflow_name = N'test-ledger',
        @run_key = N'test-run-15-bad',
        @started_by = 'cron';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50012
BEGIN
    THROW 51153, N'case 15: start_run accepted a started_by that is not schedule, manual or retry.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    INSERT INTO
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        started_by
    )
    VALUES
    (
        N'test-run-15-table',
        N'test-ledger',
        'cron'
    );
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 547
BEGIN
    THROW 51154, N'case 15: the table accepted a started_by that is not schedule, manual or retry.', 1;
END;

RAISERROR(N'PASS case 15: read_runs returns started_by and the finished steps', 0, 1) WITH NOWAIT;

/*
Case 16: a time in a result row has an offset. Every procedure that returns a
time returns datetimeoffset(3), so a client cannot read it as local time. The
check reads the described result shape and runs nothing.
*/
INSERT
    #t_described
WITH
    (TABLOCK)
(
    proc_name,
    column_name,
    type_name
)
SELECT
    proc_name = N'start_run',
    column_name = d.name,
    type_name = d.system_type_name
FROM sys.dm_exec_describe_first_result_set
(
    N'EXECUTE dbo.run_ledger_start_run @workflow_name = NULL, @run_key = NULL',
    NULL,
    0
) AS d

UNION ALL

SELECT
    proc_name = N'finish_run',
    column_name = d.name,
    type_name = d.system_type_name
FROM sys.dm_exec_describe_first_result_set
(
    N'EXECUTE dbo.run_ledger_finish_run @run_key = NULL',
    NULL,
    0
) AS d

UNION ALL

SELECT
    proc_name = N'begin_step',
    column_name = d.name,
    type_name = d.system_type_name
FROM sys.dm_exec_describe_first_result_set
(
    N'EXECUTE dbo.run_ledger_begin_step @run_key = NULL, @step_name = NULL, @effect_key = NULL',
    NULL,
    0
) AS d

UNION ALL

SELECT
    proc_name = N'finish_step',
    column_name = d.name,
    type_name = d.system_type_name
FROM sys.dm_exec_describe_first_result_set
(
    N'EXECUTE dbo.run_ledger_finish_step @run_key = NULL, @effect_key = NULL, @attempt = NULL',
    NULL,
    0
) AS d;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_described AS d
        WHERE d.column_name IN (N'scheduled_for', N'started_at', N'finished_at')
        AND   ISNULL(d.type_name, N'') = N'datetimeoffset(3)'
    );

/* start_run 2, finish_run 1, begin_step 2, finish_step 1: six time columns in all */
IF ISNULL(@count, 0) <> 6
OR EXISTS
(
    SELECT
        1/0
    FROM #t_described AS d
    WHERE d.column_name IN (N'scheduled_for', N'started_at', N'finished_at')
    AND   ISNULL(d.type_name, N'') <> N'datetimeoffset(3)'
)
BEGIN
    THROW 51160, N'case 16: a time in a result row is not datetimeoffset(3).', 1;
END;

RAISERROR(N'PASS case 16: times in result rows carry an offset', 0, 1) WITH NOWAIT;

/*
Case 17 (#28): a run is read when its schedule time or its start is in the window.
The window is 13:00Z to 14:00Z. A run scheduled for 12:30Z that started at 13:10Z
comes back once. A run scheduled and started inside the window comes back once,
not twice. A run scheduled and started before the window does not come back. A
manual run is read by its start, as before. The window before it, 12:00Z to 13:00Z,
holds the run before and the late run, which is in it by its schedule time.
The edges of the start branch: a manual run that started at exactly 13:00:00.000 is
in the 13:00Z window and not in the 12:00Z window, and one that started at exactly
14:00:00.000 is in neither. A window includes its start and leaves out its end, so
back-to-back windows read such a run once.
A run scheduled for 14:00:00.000Z that started at 13:59:59.500Z is in the 13:00Z
window by its start alone, and not in the 12:00Z window. It is the last run of the
13:00Z window, because it sorts last by its schedule time. A read of the 13:00Z
window for another workflow returns the empty result, so the start test stays
inside the workflow filter.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-late',
    @scheduled_for = '20010301 12:30:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-inside',
    @scheduled_for = '20010301 13:20:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-before',
    @scheduled_for = '20010301 12:10:00 +00:00';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-manual',
    @started_by = 'manual';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-edge-start',
    @started_by = 'manual';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-edge-end',
    @started_by = 'manual';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-17-early',
    @scheduled_for = '20010301 14:00:00 +00:00';

UPDATE
    r
SET
    r.started_at =
        CASE r.run_key
            WHEN N'test-run-17-late'
            THEN '20010301 13:10:00'
            WHEN N'test-run-17-inside'
            THEN '20010301 13:25:00'
            WHEN N'test-run-17-before'
            THEN '20010301 12:20:00'
            WHEN N'test-run-17-edge-start'
            THEN '20010301 13:00:00.000'
            WHEN N'test-run-17-edge-end'
            THEN '20010301 14:00:00.000'
            WHEN N'test-run-17-early'
            THEN '20010301 13:59:59.500'
            ELSE '20010301 13:40:00'
        END
FROM dbo.run_ledger_run AS r
WHERE r.run_key IN (N'test-run-17-late', N'test-run-17-inside', N'test-run-17-before', N'test-run-17-manual', N'test-run-17-edge-start', N'test-run-17-edge-end', N'test-run-17-early');

TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010301 13:00:00 +00:00',
    @window_end = '20010301 14:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(JSON_VALUE(@text, '$.status'), N'') <> N'ok'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-17-edge-start'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].run_key'), N'') <> N'test-run-17-manual'
OR ISNULL(JSON_VALUE(@text, '$.runs[2].run_key'), N'') <> N'test-run-17-late'
OR ISNULL(JSON_VALUE(@text, '$.runs[2].scheduled_for'), N'') <> N'2001-03-01T12:30:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[2].started_at'), N'') <> N'2001-03-01T13:10:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[3].run_key'), N'') <> N'test-run-17-inside'
OR ISNULL(JSON_VALUE(@text, '$.runs[4].run_key'), N'') <> N'test-run-17-early'
OR ISNULL(JSON_VALUE(@text, '$.runs[4].scheduled_for'), N'') <> N'2001-03-01T14:00:00.000+00:00'
OR ISNULL(JSON_VALUE(@text, '$.runs[4].started_at'), N'') <> N'2001-03-01T13:59:59.500+00:00'
OR JSON_VALUE(@text, '$.runs[5].run_key') IS NOT NULL
BEGIN
    THROW 51170, N'case 17: read_runs must return the manual run that started at the window start, the manual run, the late run, the run inside and the run scheduled for the window end that started inside it, once each, and not the run before the window or the manual run that started at the window end.', 1;
END;

/* The row form reads the same runs: five rows, each run once */
TRUNCATE TABLE #t_rows;

INSERT
    #t_rows
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010301 13:00:00 +00:00',
    @window_end = '20010301 14:00:00 +00:00',
    @as_json = 0;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_rows AS t
    );

IF ISNULL(@count, 0) <> 5
BEGIN
    THROW 51171, N'case 17: the row form of read_runs must return five runs, each once.', 1;
END;

/*
The window before holds the run before it and the late run, which is in it by its schedule time.
The manual run that started at 13:00:00.000 is not here, because a window leaves out its end.
The early run, scheduled for 14:00:00.000 and started at 13:59:59.500, is not here either.
*/
TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010301 12:00:00 +00:00',
    @window_end = '20010301 13:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

/* The late run is here by its schedule time, the run before by both times */
IF ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-17-before'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].run_key'), N'') <> N'test-run-17-late'
OR JSON_VALUE(@text, '$.runs[2].run_key') IS NOT NULL
BEGIN
    THROW 51172, N'case 17: the window before must hold the run before and the late run, by schedule time, and nothing else.', 1;
END;

/* A read of the 13:00Z window for a workflow with no runs is empty: the start test is inside the workflow filter */
TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger-none',
    @window_start = '20010301 13:00:00 +00:00',
    @window_end = '20010301 14:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(@text, N'') <> N'{"status":"empty","runs":[]}'
BEGIN
    THROW 51173, N'case 17: a read of the window for a workflow with no runs must return exactly {"status":"empty","runs":[]}.', 1;
END;

RAISERROR(N'PASS case 17: read_runs reads a run by its schedule time or its start, once', 0, 1) WITH NOWAIT;

/*
Case 18 (#418): a run can end as incomplete. The run finished and its report went
out, but some checks did not run. finish_run takes it with the rules of succeeded:
a started step refuses it (50022), a second call with the same status changes
nothing, another end status after it is refused (50023). start_run on a run that
ended incomplete answers restarted and opens it again, as for failed, because a
retry may build the whole list. read_runs returns the status.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-18',
    @scheduled_for = '20010601 07:00:00 +00:00';

TRUNCATE TABLE #t_finish_run;

INSERT
    #t_finish_run
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-18',
    @run_status = 'incomplete';

SELECT
    @status =
    (
        SELECT
            t.status
        FROM #t_finish_run AS t
    ),
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_run AS t
    ),
    @text =
    (
        SELECT
            t.run_status
        FROM #t_finish_run AS t
    );

IF ISNULL(@status, '') <> 'ok'
OR ISNULL(@changed, 0) <> 1
OR ISNULL(@text, N'') <> N'incomplete'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-18'
    AND   r.status = 'incomplete'
    AND   r.finished_at IS NOT NULL
)
BEGIN
    THROW 51180, N'case 18: finish_run with incomplete did not end the run as incomplete.', 1;
END;

/* A second call with the same status changes nothing */
TRUNCATE TABLE #t_finish_run;

INSERT
    #t_finish_run
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-18',
    @run_status = 'incomplete';

SELECT
    @changed =
    (
        SELECT
            t.changed
        FROM #t_finish_run AS t
    );

IF ISNULL(@changed, 1) <> 0
BEGIN
    THROW 51181, N'case 18: a second finish_run with incomplete changed the run.', 1;
END;

/* Another end status after incomplete is refused (50023), whichever it is */
SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-18',
        @run_status = 'succeeded';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50023
BEGIN
    THROW 51182, N'case 18: an incomplete run ended again as succeeded, or raised another error than 50023.', 1;
END;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-18',
        @run_status = 'failed';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50023
BEGIN
    THROW 51183, N'case 18: an incomplete run ended again as failed, or raised another error than 50023.', 1;
END;

/* The other direction: a succeeded run cannot end as incomplete */
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-18-ok',
    @scheduled_for = '20010601 08:00:00 +00:00';

EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-18-ok',
    @run_status = 'succeeded';

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-18-ok',
        @run_status = 'incomplete';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50023
BEGIN
    THROW 51184, N'case 18: a succeeded run ended again as incomplete, or raised another error than 50023.', 1;
END;

/* start_run on the incomplete run opens it again */
TRUNCATE TABLE #t_start;

INSERT
    #t_start
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-18',
    @scheduled_for = '20010601 07:00:00 +00:00';

SELECT
    @decision =
    (
        SELECT
            t.decision
        FROM #t_start AS t
    ),
    @attempts =
    (
        SELECT
            t.attempts
        FROM #t_start AS t
    );

IF ISNULL(@decision, '') <> 'restarted'
OR ISNULL(@attempts, 0) <> 2
OR NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-18'
    AND   r.status = 'running'
    AND   r.finished_at IS NULL
)
BEGIN
    THROW 51185, N'case 18: an incomplete run was not opened again by start_run.', 1;
END;

/* A run with a started step cannot end as incomplete: the same rule as succeeded */
EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-18',
    @step_name = N'send-report',
    @effect_key = N'test-effect-18',
    @decision = @decision OUTPUT,
    @attempts = @attempts OUTPUT;

SELECT
    @err = NULL;

BEGIN TRY
    EXECUTE dbo.run_ledger_finish_run
        @run_key = N'test-run-18',
        @run_status = 'incomplete';
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

IF ISNULL(@err, 0) <> 50022
OR NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-18'
    AND   r.status = 'running'
)
BEGIN
    THROW 51186, N'case 18: a run with a started step ended as incomplete, or raised another error than 50022.', 1;
END;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-18',
    @effect_key = N'test-effect-18',
    @attempt = @attempts;

EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-18',
    @run_status = 'incomplete';

/* read_runs returns the status, in both forms */
TRUNCATE TABLE #t_json;

INSERT
    #t_json
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010601 07:00:00 +00:00',
    @window_end = '20010601 09:00:00 +00:00',
    @as_json = 1;

SELECT
    @text =
    (
        SELECT
            j.result
        FROM #t_json AS j
    );

IF ISNULL(JSON_VALUE(@text, '$.runs[0].run_key'), N'') <> N'test-run-18'
OR ISNULL(JSON_VALUE(@text, '$.runs[0].status'), N'') <> N'incomplete'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].run_key'), N'') <> N'test-run-18-ok'
OR ISNULL(JSON_VALUE(@text, '$.runs[1].status'), N'') <> N'succeeded'
OR JSON_VALUE(@text, '$.runs[2].run_key') IS NOT NULL
BEGIN
    THROW 51187, N'case 18: the JSON of read_runs must return the incomplete run with status incomplete and the succeeded run with succeeded.', 1;
END;

TRUNCATE TABLE #t_rows;

INSERT
    #t_rows
WITH
    (TABLOCK)
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'test-ledger',
    @window_start = '20010601 07:00:00 +00:00',
    @window_end = '20010601 09:00:00 +00:00',
    @as_json = 0;

SELECT
    @count =
    (
        SELECT
            COUNT_BIG(*)
        FROM #t_rows AS t
        WHERE t.run_key = N'test-run-18'
        AND   t.run_status = 'incomplete'
    );

IF ISNULL(@count, 0) <> 1
BEGIN
    THROW 51188, N'case 18: the row form of read_runs must return the incomplete run with run_status incomplete.', 1;
END;

RAISERROR(N'PASS case 18: finish_run takes incomplete, start_run opens it again, read_runs returns it', 0, 1) WITH NOWAIT;

/* Clean up again: leave none of this test behind */
DELETE
    s
FROM dbo.run_ledger_step AS s
JOIN dbo.run_ledger_run AS r
  ON r.run_key = s.run_key
WHERE r.workflow_name = N'test-ledger';

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.workflow_name = N'test-ledger';

IF DATABASE_PRINCIPAL_ID(N'run_ledger_test_writer') IS NOT NULL
BEGIN
    DROP USER run_ledger_test_writer;
END;

IF DATABASE_PRINCIPAL_ID(N'run_ledger_test_reader') IS NOT NULL
BEGIN
    DROP USER run_ledger_test_reader;
END;

/*
Case 19: install.sql adds the status CHECK back when it is missing, and swaps one
that lacks incomplete. A CHECK dropped by hand, or lost to a failed swap, must not
stay lost (#418). Each state is made by hand, install.sql runs again through :r,
and the batch after it reads the constraint and tries a row with it.

:r takes its path from the folder sqlcmd runs in, so run this file from the root of
the repository, as the README does. The batches below do not share variables, so
:ON ERROR EXIT keeps the rule that the first wrong result ends the script.
*/
:ON ERROR EXIT

IF OBJECT_ID(N'dbo.run_ledger_run', N'U') IS NULL
BEGIN
    THROW 51190, N'case 19: the run table is missing.', 1;
END;

IF EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
)
BEGIN
    ALTER TABLE
        dbo.run_ledger_run
    DROP CONSTRAINT
        ck_run_ledger_run_status;
END;
GO

:r components/run-ledger/install.sql

DECLARE
    @err integer = NULL,
    @this_status varchar(20) = NULL;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51191, N'case 19: install.sql did not add the status CHECK back, with incomplete, after it was dropped by hand.', 1;
END;

BEGIN TRY
    INSERT
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        status,
        finished_at
    )
    VALUES
        (N'test-run-19', N'test-ledger', 'not-a-status', SYSUTCDATETIME());
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER(),
        @this_status = IIF(ERROR_MESSAGE() LIKE N'%ck_run_ledger_run_status%', 'status', 'other');
END CATCH;

IF ISNULL(@err, 0) <> 547
OR ISNULL(@this_status, 'none') <> 'status'
BEGIN
    THROW 51192, N'case 19: the restored status CHECK did not refuse a status that is not running, succeeded, failed or incomplete (error 547).', 1;
END;

/* The CHECK from before #418, made by hand: the swap must replace it */
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK
    (status IN ('running', 'succeeded', 'failed'));
GO

:r components/run-ledger/install.sql

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51193, N'case 19: install.sql did not replace a status CHECK that lacks incomplete.', 1;
END;

IF
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
) <> 1
BEGIN
    THROW 51194, N'case 19: the run table must hold exactly one status CHECK after install.sql.', 1;
END;


/* The same table made by hand: the old CHECK under a system name, then under another name */
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CHECK
    (status IN ('running', 'succeeded', 'failed'));
GO

:r components/run-ledger/install.sql

IF
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.definition LIKE N'%[[]status]%'
    AND   cc.definition NOT LIKE N'%finished_at%'
    AND   cc.definition NOT LIKE N'%started_by%'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_not_trusted = 0
) <> 1
OR EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.definition LIKE N'%[[]status]%'
    AND   cc.definition NOT LIKE N'%finished_at%'
    AND   cc.definition NOT LIKE N'%started_by%'
    AND   cc.definition NOT LIKE N'%incomplete%'
)
OR
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
) <> 3
BEGIN
    THROW 51195, N'case 19: a status CHECK under a system name was not swapped for one with incomplete, or the other two CHECKs of the table changed.', 1;
END;

DECLARE
    @old_name sysname = (
        SELECT
            cc.name
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
        AND   cc.definition LIKE N'%[[]status]%'
        AND   cc.definition NOT LIKE N'%finished_at%'
        AND   cc.definition NOT LIKE N'%started_by%'
    ),
    @sql nvarchar(max) = NULL;

SELECT
    @sql = N'ALTER TABLE dbo.run_ledger_run DROP CONSTRAINT ' + QUOTENAME(@old_name) + N';
             ALTER TABLE dbo.run_ledger_run ADD CONSTRAINT ck_status_of_the_run_by_hand CHECK (status IN (''running'', ''succeeded'', ''failed''));';

EXECUTE sys.sp_executesql
    @sql;
GO

:r components/run-ledger/install.sql

IF
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.definition LIKE N'%[[]status]%'
    AND   cc.definition NOT LIKE N'%finished_at%'
    AND   cc.definition NOT LIKE N'%started_by%'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_not_trusted = 0
) <> 1
OR EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.definition LIKE N'%[[]status]%'
    AND   cc.definition NOT LIKE N'%finished_at%'
    AND   cc.definition NOT LIKE N'%started_by%'
    AND   cc.definition NOT LIKE N'%incomplete%'
)
OR
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
) <> 3
BEGIN
    THROW 51196, N'case 19: a status CHECK under another name was not swapped for one with incomplete, or the other two CHECKs of the table changed.', 1;
END;

RAISERROR(N'PASS case 19: install.sql adds a missing status CHECK and swaps one that lacks incomplete, under any name', 0, 1) WITH NOWAIT;

/*
Case 20 (#418): finish_run takes only the lower-case words succeeded, failed and
incomplete. The database collation ignores case and IN ignores trailing blanks,
so 'Incomplete', 'SUCCEEDED' and 'incomplete ' would be stored as sent, and
read_runs would return a status that the missed-run alarm refuses. Each one is
error 50020 and leaves the run running.
*/
EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-20',
    @scheduled_for = '20010701 07:00:00 +00:00';

DECLARE
    @err20 integer = NULL,
    @bad20 varchar(20) = NULL,
    @wrong20 nvarchar(400) = N'';

DECLARE
    bad_words
CURSOR
    LOCAL
    FAST_FORWARD
FOR
SELECT
    w.word
FROM
(
    VALUES
        (CONVERT(varchar(20), 'Incomplete')),
        ('INCOMPLETE'),
        ('incomplete '),
        ('Succeeded'),
        ('SUCCEEDED'),
        ('succeeded '),
        ('Failed'),
        ('FAILED'),
        ('failed ')
) AS w (word);

OPEN bad_words;
FETCH NEXT FROM bad_words INTO @bad20;

WHILE @@FETCH_STATUS = 0
BEGIN
    SELECT
        @err20 = NULL;

    BEGIN TRY
        EXECUTE dbo.run_ledger_finish_run
            @run_key = N'test-run-20',
            @run_status = @bad20;
    END TRY
    BEGIN CATCH
        SELECT
            @err20 = ERROR_NUMBER();
    END CATCH;

    IF ISNULL(@err20, 0) <> 50020
    BEGIN
        SELECT
            @wrong20 += N'[' + @bad20 + N'] ';
    END;

    FETCH NEXT FROM bad_words INTO @bad20;
END;

CLOSE bad_words;
DEALLOCATE bad_words;

IF @wrong20 <> N''
BEGIN
    THROW 51200, N'case 20: finish_run did not refuse (50020) a status that is not exactly succeeded, failed or incomplete in lower case with no trailing blank.', 1;
END;

IF
(
    SELECT
        COUNT_BIG(*)
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-20'
    AND   r.status = 'running'
    AND   r.finished_at IS NULL
) <> 1
BEGIN
    THROW 51201, N'case 20: a refused finish_run changed the run.', 1;
END;

EXECUTE dbo.run_ledger_finish_run
    @run_key = N'test-run-20',
    @run_status = 'incomplete';

IF
(
    SELECT
        COUNT_BIG(*)
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-20'
    AND   r.status = 'incomplete'
) <> 1
BEGIN
    THROW 51202, N'case 20: finish_run did not end the run as incomplete with the exact word.', 1;
END;

RAISERROR(N'PASS case 20: finish_run takes only the exact lower-case words', 0, 1) WITH NOWAIT;
GO

/*
Case 21 (#430): the status CHECK swap in install.sql, in the states that case 19
does not make. Each state is made by hand, install.sql runs again through :r, and
the batch after it reads the CHECKs of the table by name and tries what they hold.
The list of names is exact, so a CHECK that was dropped or added by mistake fails
the case. :r takes its path from the folder sqlcmd runs in, as case 19 does.

A. Two status CHECKs at once, one with incomplete and one without: the one without
   goes, the one with stays.
B. Two status CHECKs without incomplete: both go, one with incomplete is added.
C. The add fails after the drop (a row holds a status that the new CHECK refuses,
   because the old CHECK was disabled when it was stored): the old CHECK must be back,
   and install.sql must then swap it once the row is gone. The failed run prints its
   error (547) on purpose, so this part runs with :ON ERROR IGNORE.
D. A CHECK on status and attempts, and a CHECK on status or attempts, are not status
   CHECKs: neither is touched.
F. The status CHECK is gone and a CHECK on status and attempts that lists incomplete
   is in its place: that CHECK is not a status CHECK, so the status CHECK is added.
G. A hand CHECK on status alone that holds the word incomplete and refuses it
   (status <> 'incomplete') is not the status CHECK: it stays, the old CHECK goes,
   and the status CHECK is added, so incomplete is refused loud and bogus is refused.
E. A status CHECK that lists incomplete but is disabled, and one that is enabled but
   not trusted, end enabled and trusted, and refuse a bad status.
H. The enable fails after the old CHECK was dropped (a bad row sits under a disabled
   status CHECK): both CHECKs are back as they were, and the swap goes through once
   the row is gone. Prints error 547 on purpose, like C.
I. A NOT FOR REPLICATION status CHECK is never trusted by WITH CHECK, so install.sql
   leaves it alone: its modify_date does not move over three runs.
J. A disabled CHECK on status alone under the standard name whose text is not the
   standard text (the same four words in another order) is dropped and not enabled,
   and the standard CHECK is added under that name. A second run does not swap the standard CHECK: its modify_date
   does not move.
K. A CHECK under the standard name that reads status and attempts is not a status
   CHECK and is not ours to drop: install.sql stops (error 50060, which this case
   cannot read, so it is checked by hand) and leaves that CHECK and adds none. The
   failed run prints its error on purpose, so this part runs with :ON ERROR IGNORE.
L. A NOT FOR REPLICATION status CHECK with the standard text that is disabled is
   enabled, and it stays NOT FOR REPLICATION. It then refuses a bad status.
M. A hand CHECK that holds the four words in another order, under another name, is
   not the standard CHECK: it stays and the standard CHECK is added beside it.
N. A NOT FOR REPLICATION status CHECK with the standard text that is disabled over a
   stored bad row: the enable runs WITH CHECK and fails (error 547, printed on
   purpose), so the CHECK stays disabled and the row stays.
*/

/*
No run may hold an incomplete status while the old CHECKs of states A to D are on the
table, because adding them would refuse the row
*/
DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.workflow_name = N'test-ledger';

/* A: the right CHECK is there, so the one by hand is a second status CHECK */
ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51210, N'case 21: with a status CHECK that lists incomplete and one that does not, install.sql must drop only the one that does not.', 1;
END;

/* B: two status CHECKs, neither with incomplete, one under a system name */
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));

ALTER TABLE
    dbo.run_ledger_run
ADD CHECK
    (status <> 'incompleat');
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51211, N'case 21: with two status CHECKs that lack incomplete, install.sql must drop both and add one that lists incomplete.', 1;
END;

/*
C: the old CHECK is disabled, a row that it would refuse is stored under it, and
the swap cannot add the new CHECK
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_hand_status_old;

INSERT
    dbo.run_ledger_run
(
    run_key,
    workflow_name,
    status,
    finished_at
)
VALUES
    (N'test-run-21', N'test-ledger', 'bogus', SYSUTCDATETIME());
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_hand_status_old,ck_run_ledger_run_finished,ck_run_ledger_run_started_by'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_hand_status_old'
    AND   cc.definition NOT LIKE N'%incomplete%'
)
BEGIN
    THROW 51212, N'case 21: when the new status CHECK cannot be added, the old status CHECK must be back, and no status CHECK may be added or lost.', 1;
END;

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.run_key = N'test-run-21';
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51213, N'case 21: install.sql did not swap the old status CHECK once the row that blocked the add was gone.', 1;
END;

/*
D: CHECKs on status and one more column. The first lists incomplete (with attempts)
and the second does not
*/
ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_and_attempts
CHECK
    (status IN ('running', 'succeeded', 'failed', 'incomplete') AND attempts >= 1);

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_or_attempts
CHECK
    (status <> 'succeeded' OR attempts <= 50);
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_hand_status_and_attempts,ck_hand_status_or_attempts,ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51214, N'case 21: install.sql dropped or changed a CHECK that reads status and attempts, or did not leave one status CHECK that lists incomplete.', 1;
END;

/*
F: the status CHECK is dropped and the status-and-attempts CHECK, which lists
incomplete, is still there
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_hand_status_and_attempts,ck_hand_status_or_attempts,ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51218, N'case 21: with the status CHECK gone and a CHECK on status and attempts that lists incomplete in place, install.sql must add the status CHECK.', 1;
END;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_status_and_attempts;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_status_or_attempts;

/*
G: the old CHECK, and a hand CHECK on status alone that holds the word incomplete
and refuses it, with no status CHECK
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_not_incomplete
CHECK
    (status <> 'incomplete');
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    ),
    @incomplete_err integer = NULL,
    @incomplete_check sysname = NULL,
    @bogus_err integer = NULL,
    @bogus_check sysname = NULL;

IF ISNULL(@names, N'') <> N'ck_hand_not_incomplete,ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51219, N'case 21: a hand CHECK on status alone that holds the word incomplete is not the status CHECK: install.sql must keep it, drop the old CHECK and add the status CHECK.', 1;
END;

BEGIN TRY
    INSERT
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        status,
        finished_at
    )
    VALUES
        (N'test-run-21', N'test-ledger', 'incomplete', SYSUTCDATETIME());
END TRY
BEGIN CATCH
    SELECT
        @incomplete_err = ERROR_NUMBER(),
        @incomplete_check = IIF(ERROR_MESSAGE() LIKE N'%ck_hand_not_incomplete%', N'hand', N'other');
END CATCH;

BEGIN TRY
    INSERT
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        status,
        finished_at
    )
    VALUES
        (N'test-run-21', N'test-ledger', 'bogus', SYSUTCDATETIME());
END TRY
BEGIN CATCH
    SELECT
        @bogus_err = ERROR_NUMBER(),
        @bogus_check = IIF(ERROR_MESSAGE() LIKE N'%ck_run_ledger_run_status%', N'status', N'other');
END CATCH;

IF ISNULL(@incomplete_err, 0) <> 547
OR ISNULL(@incomplete_check, N'none') <> N'hand'
OR ISNULL(@bogus_err, 0) <> 547
OR ISNULL(@bogus_check, N'none') <> N'status'
BEGIN
    THROW 51224, N'case 21: with a CHECK that refuses incomplete beside it, the table must refuse incomplete (547, that CHECK) and bogus (547, the status CHECK).', 1;
END;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_not_incomplete;

/* E: the status CHECK is there, and lists incomplete, but is disabled */
ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

DECLARE
    @err integer = NULL,
    @this_status varchar(20) = NULL;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
OR
(
    SELECT
        COUNT_BIG(*)
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
) <> 3
BEGIN
    THROW 51215, N'case 21: a status CHECK that lists incomplete but was disabled must end enabled and trusted, and be the only status CHECK.', 1;
END;

BEGIN TRY
    INSERT
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        status,
        finished_at
    )
    VALUES
        (N'test-run-21', N'test-ledger', 'bogus', SYSUTCDATETIME());
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER(),
        @this_status = IIF(ERROR_MESSAGE() LIKE N'%ck_run_ledger_run_status%', 'status', 'other');
END CATCH;

IF ISNULL(@err, 0) <> 547
OR ISNULL(@this_status, 'none') <> 'status'
BEGIN
    THROW 51216, N'case 21: the status CHECK that was disabled did not refuse (547) a status that is not a status after install.sql.', 1;
END;

/* E: enabled again by hand, without WITH CHECK, so it is enabled and not trusted */
ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
CHECK CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51217, N'case 21: a status CHECK that lists incomplete and is enabled but not trusted must end trusted after install.sql.', 1;
END;

/*
H: the old CHECK and the status CHECK are both disabled, and a row that the status
CHECK refuses is stored. The swap drops the old CHECK, and the enable of the status
CHECK fails (547), so the transaction must put the old CHECK back and leave the
status CHECK as it was, disabled.
*/
ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_hand_status_old;

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

INSERT
    dbo.run_ledger_run
(
    run_key,
    workflow_name,
    status,
    finished_at
)
VALUES
    (N'test-run-21', N'test-ledger', 'bogus', SYSUTCDATETIME());
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_hand_status_old,ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_hand_status_old'
    AND   cc.is_disabled = 1
)
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_disabled = 1
)
BEGIN
    THROW 51225, N'case 21: when the enable of the status CHECK fails after the old CHECK was dropped, both CHECKs must be back as they were.', 1;
END;

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.run_key = N'test-run-21';
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51226, N'case 21: install.sql did not swap the old CHECK and enable the status CHECK once the row that blocked the enable was gone.', 1;
END;

/*
I: the status CHECK is NOT FOR REPLICATION. SQL Server never trusts such a CHECK, so
WITH CHECK CHECK CONSTRAINT would run again on every install and change its
modify_date. Its modify_date is read after each of three runs, and all three must be
the same, so a run that enables it again shows. The pause makes a change show.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK NOT FOR REPLICATION
    (status IN ('running', 'succeeded', 'failed', 'incomplete'));

CREATE TABLE
    #nfr_modified
(
    modified datetime NOT NULL
);

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_not_for_replication = 1
    AND   cc.is_not_trusted = 1
)
BEGIN
    THROW 51227, N'case 21: the NOT FOR REPLICATION status CHECK was not made, so the state under test is not there.', 1;
END;
GO

WAITFOR DELAY '00:00:00.100';
GO

:r components/run-ledger/install.sql

INSERT
    #nfr_modified
(
    modified
)
SELECT
    cc.modify_date
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
AND   cc.name = N'ck_run_ledger_run_status';

WAITFOR DELAY '00:00:00.100';
GO

:r components/run-ledger/install.sql

INSERT
    #nfr_modified
(
    modified
)
SELECT
    cc.modify_date
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
AND   cc.name = N'ck_run_ledger_run_status';

WAITFOR DELAY '00:00:00.100';
GO

:r components/run-ledger/install.sql

INSERT
    #nfr_modified
(
    modified
)
SELECT
    cc.modify_date
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
AND   cc.name = N'ck_run_ledger_run_status';

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF
(
    SELECT
        COUNT_BIG(*)
    FROM #nfr_modified
) <> 3
OR
(
    SELECT
        COUNT_BIG(DISTINCT n.modified)
    FROM #nfr_modified AS n
) <> 1
OR ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
BEGIN
    THROW 51228, N'case 21: install.sql changed a NOT FOR REPLICATION status CHECK that lists incomplete on a run after the first.', 1;
END;

DROP TABLE
    #nfr_modified;

/* The table goes back to the standard status CHECK for the cases after this one */
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%incomplete%'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
    AND   cc.is_not_for_replication = 0
)
BEGIN
    THROW 51229, N'case 21: install.sql did not add the standard status CHECK after the NOT FOR REPLICATION one was dropped.', 1;
END;

/*
M: no standard CHECK, and a hand CHECK under another name that holds the four words
in another order. Its text is not the standard text, so the standard CHECK is added
beside it.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_reordered
CHECK
    (status IN ('failed', 'running', 'incomplete', 'succeeded'));
GO

:r components/run-ledger/install.sql

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_hand_status_reordered,ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition COLLATE Latin1_General_BIN2 = N'([status]=''incomplete'' OR [status]=''failed'' OR [status]=''succeeded'' OR [status]=''running'')'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51235, N'case 21: a hand CHECK that holds the four words in another order is not the standard CHECK: install.sql must keep it and add the standard CHECK.', 1;
END;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_status_reordered;
GO

/*
J: a disabled CHECK on status alone under the standard name, with the four words in
another order. The add of the standard CHECK under that name fails 2714 unless it is dropped
first. After the swap a second run must leave the standard CHECK alone, so its
modify_date is read after each run and both must be the same.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK
    (status IN ('failed', 'running', 'incomplete', 'succeeded'));

/* Disabled too, so the install must not try to enable a CHECK that it drops */
ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

CREATE TABLE
    #swap_modified
(
    modified datetime NOT NULL
);
GO

WAITFOR DELAY '00:00:00.100';
GO

:r components/run-ledger/install.sql

INSERT
    #swap_modified
(
    modified
)
SELECT
    cc.modify_date
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
AND   cc.name = N'ck_run_ledger_run_status';

WAITFOR DELAY '00:00:00.100';
GO

:r components/run-ledger/install.sql

INSERT
    #swap_modified
(
    modified
)
SELECT
    cc.modify_date
FROM sys.check_constraints AS cc
WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
AND   cc.name = N'ck_run_ledger_run_status';

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition COLLATE Latin1_General_BIN2 = N'([status]=''incomplete'' OR [status]=''failed'' OR [status]=''succeeded'' OR [status]=''running'')'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
)
BEGIN
    THROW 51230, N'case 21: install.sql did not replace a status CHECK under the standard name whose text is not the standard text.', 1;
END;

IF
(
    SELECT
        COUNT_BIG(*)
    FROM #swap_modified
) <> 2
OR
(
    SELECT
        COUNT_BIG(DISTINCT m.modified)
    FROM #swap_modified AS m
) <> 1
BEGIN
    THROW 51231, N'case 21: install.sql swapped the standard status CHECK again on a second run.', 1;
END;

DROP TABLE
    #swap_modified;

/*
J2: the CHECK of J again, disabled, over a stored bad row. The add of the standard
CHECK fails with error 547, printed on purpose, and the transaction must bring the
CHECK of J back, so a failed install never leaves the table with no status CHECK.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK
    (status IN ('failed', 'running', 'incomplete', 'succeeded'));

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

INSERT
    dbo.run_ledger_run
(
    run_key,
    workflow_name,
    status,
    finished_at
)
VALUES
    (N'test-run-21-j2', N'test-ledger', 'bogus', SYSUTCDATETIME());
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_disabled = 1
)
BEGIN
    THROW 51237, N'case 21: a failed install dropped the CHECK under the standard name and did not put it back.', 1;
END;

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.run_key = N'test-run-21-j2';
GO

:r components/run-ledger/install.sql

/*
K: a CHECK under the standard name that reads status and attempts. It is not a status
CHECK, so install.sql must stop and leave it as it is, and add no other CHECK.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK
    (status IN ('running', 'succeeded', 'failed', 'incomplete') AND attempts >= 0);
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

DECLARE
    @names nvarchar(4000) =
    (
        SELECT
            STRING_AGG(CONVERT(nvarchar(4000), cc.name), N',') WITHIN GROUP (ORDER BY cc.name)
        FROM sys.check_constraints AS cc
        WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    );

IF ISNULL(@names, N'') <> N'ck_run_ledger_run_finished,ck_run_ledger_run_started_by,ck_run_ledger_run_status'
OR NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.definition LIKE N'%attempts%'
)
BEGIN
    THROW 51232, N'case 21: install.sql dropped or changed a CHECK under the standard name that reads status and attempts.', 1;
END;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

/*
K2: the CHECK of K beside a CHECK with the standard text under another name and an
old CHECK without incomplete. Here the install does not need the name, so a run
without the guard would drop the old CHECK and end with no error. The guard must
stop the install first, so the old CHECK is still there after it.
*/
ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_hand_status_exact
CHECK
    (status IN ('running', 'succeeded', 'failed', 'incomplete'));

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK
    (status IN ('running', 'succeeded', 'failed', 'incomplete') AND attempts >= 0);

ALTER TABLE
    dbo.run_ledger_run
WITH NOCHECK ADD CONSTRAINT
    ck_hand_status_old
CHECK
    (status IN ('running', 'succeeded', 'failed'));
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_hand_status_old'
)
BEGIN
    THROW 51238, N'case 21: install.sql changed the table before it stopped on a CHECK under the standard name that is not a status CHECK.', 1;
END;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_status_old;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_hand_status_exact;

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

/*
L: the standard text, NOT FOR REPLICATION, and disabled. WITH CHECK never makes it
trusted, but the install must still enable it, or a bad status could be stored.
*/
ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK NOT FOR REPLICATION
    (status IN ('running', 'succeeded', 'failed', 'incomplete'));

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_not_for_replication = 1
    AND   cc.is_disabled = 1
)
BEGIN
    THROW 51233, N'case 21: the disabled NOT FOR REPLICATION status CHECK was not made, so the state under test is not there.', 1;
END;
GO

:r components/run-ledger/install.sql

DECLARE
    @err integer = NULL;

BEGIN TRY
    INSERT
        dbo.run_ledger_run
    (
        run_key,
        workflow_name,
        status,
        finished_at
    )
    VALUES
        (N'test-run-21', N'test-ledger', 'bogus', SYSUTCDATETIME());
END TRY
BEGIN CATCH
    SELECT
        @err = ERROR_NUMBER();
END CATCH;

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.run_key = N'test-run-21';

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_not_for_replication = 1
    AND   cc.is_disabled = 0
)
OR ISNULL(@err, 0) <> 547
BEGIN
    THROW 51234, N'case 21: install.sql did not enable a disabled NOT FOR REPLICATION status CHECK, or it still stores a bad status.', 1;
END;

/* The table goes back to the standard status CHECK for the cases after this one */
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_disabled = 0
    AND   cc.is_not_trusted = 0
    AND   cc.is_not_for_replication = 0
)
BEGIN
    THROW 51236, N'case 21: install.sql did not add the standard status CHECK after the NOT FOR REPLICATION one was dropped again.', 1;
END;

/*
N: the standard text, NOT FOR REPLICATION, disabled, over a stored bad row. The
enable runs WITH CHECK, so it fails with error 547, printed on purpose, and the
transaction rolls back: the CHECK stays disabled and the row stays. An enable
written without WITH CHECK would succeed and leave the bad row under an enabled
CHECK.
*/
ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;

ALTER TABLE
    dbo.run_ledger_run
ADD CONSTRAINT
    ck_run_ledger_run_status
CHECK NOT FOR REPLICATION
    (status IN ('running', 'succeeded', 'failed', 'incomplete'));

ALTER TABLE
    dbo.run_ledger_run
NOCHECK CONSTRAINT
    ck_run_ledger_run_status;

INSERT
    dbo.run_ledger_run
(
    run_key,
    workflow_name,
    status,
    finished_at
)
VALUES
    (N'test-run-21-n', N'test-ledger', 'bogus', SYSUTCDATETIME());
GO

:ON ERROR IGNORE
:r components/run-ledger/install.sql
:ON ERROR EXIT

IF NOT EXISTS
(
    SELECT
        1/0
    FROM sys.check_constraints AS cc
    WHERE cc.parent_object_id = OBJECT_ID(N'dbo.run_ledger_run', N'U')
    AND   cc.name = N'ck_run_ledger_run_status'
    AND   cc.is_not_for_replication = 1
    AND   cc.is_disabled = 1
)
OR NOT EXISTS
(
    SELECT
        1/0
    FROM dbo.run_ledger_run AS r
    WHERE r.run_key = N'test-run-21-n'
)
BEGIN
    THROW 51239, N'case 21: a disabled NOT FOR REPLICATION status CHECK over a stored bad row must stay disabled and keep the row when install.sql cannot enable it WITH CHECK (547).', 1;
END;

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.run_key = N'test-run-21-n';

ALTER TABLE
    dbo.run_ledger_run
DROP CONSTRAINT
    ck_run_ledger_run_status;
GO

:r components/run-ledger/install.sql

RAISERROR(N'PASS case 21: install.sql swaps only status CHECKs, keeps the old one when the add or the enable fails, replaces a CHECK under the standard name, and enables and trusts the one it keeps', 0, 1) WITH NOWAIT;
GO

/*
Case 22 (#430): finish_step takes only the lower-case words finished and failed,
as finish_run does for its words. The database collation ignores case and IN
ignores trailing blanks, so 'FINISHED' and 'failed ' would be stored as sent.
Each one is error 50040 and leaves the claim started.
*/
DECLARE
    @decision22 varchar(20) = NULL,
    @attempts22 integer = NULL,
    @err22 integer = NULL,
    @bad22 varchar(20) = NULL,
    @wrong22 nvarchar(400) = N'';

EXECUTE dbo.run_ledger_start_run
    @workflow_name = N'test-ledger',
    @run_key = N'test-run-22',
    @scheduled_for = '20010702 07:00:00 +00:00';

EXECUTE dbo.run_ledger_begin_step
    @run_key = N'test-run-22',
    @step_name = N'send-report',
    @effect_key = N'test-effect-22',
    @decision = @decision22 OUTPUT,
    @attempts = @attempts22 OUTPUT;

IF ISNULL(@decision22, '') <> 'go'
OR ISNULL(@attempts22, 0) <> 1
BEGIN
    THROW 51220, N'case 22: the first call did not get go.', 1;
END;

DECLARE
    bad_words
CURSOR
    LOCAL
    FAST_FORWARD
FOR
SELECT
    w.word
FROM
(
    VALUES
        (CONVERT(varchar(20), 'Finished')),
        ('FINISHED'),
        ('finished '),
        ('Failed'),
        ('FAILED'),
        ('failed ')
) AS w (word);

OPEN bad_words;
FETCH NEXT FROM bad_words INTO @bad22;

WHILE @@FETCH_STATUS = 0
BEGIN
    SELECT
        @err22 = NULL;

    BEGIN TRY
        EXECUTE dbo.run_ledger_finish_step
            @run_key = N'test-run-22',
            @effect_key = N'test-effect-22',
            @attempt = @attempts22,
            @step_status = @bad22;
    END TRY
    BEGIN CATCH
        SELECT
            @err22 = ERROR_NUMBER();
    END CATCH;

    IF ISNULL(@err22, 0) <> 50040
    BEGIN
        SELECT
            @wrong22 += N'[' + @bad22 + N'] ';
    END;

    FETCH NEXT FROM bad_words INTO @bad22;
END;

CLOSE bad_words;
DEALLOCATE bad_words;

IF @wrong22 <> N''
BEGIN
    THROW 51221, N'case 22: finish_step did not refuse (50040) a status that is not exactly finished or failed in lower case with no trailing blank.', 1;
END;

IF
(
    SELECT
        COUNT_BIG(*)
    FROM dbo.run_ledger_step AS s
    WHERE s.effect_key = N'test-effect-22'
    AND   s.status = 'started'
    AND   s.finished_at IS NULL
) <> 1
BEGIN
    THROW 51222, N'case 22: a refused finish_step changed the claim.', 1;
END;

EXECUTE dbo.run_ledger_finish_step
    @run_key = N'test-run-22',
    @effect_key = N'test-effect-22',
    @attempt = @attempts22,
    @step_status = 'finished';

IF
(
    SELECT
        COUNT_BIG(*)
    FROM dbo.run_ledger_step AS s
    WHERE s.effect_key = N'test-effect-22'
    AND   CONVERT(varbinary(20), s.status) = CONVERT(varbinary(20), 'finished')
) <> 1
BEGIN
    THROW 51223, N'case 22: finish_step did not end the claim as finished with the exact word.', 1;
END;

RAISERROR(N'PASS case 22: finish_step takes only the exact lower-case words', 0, 1) WITH NOWAIT;

DELETE
    s
FROM dbo.run_ledger_step AS s
JOIN dbo.run_ledger_run AS r
  ON r.run_key = s.run_key
WHERE r.workflow_name = N'test-ledger';

DELETE
    r
FROM dbo.run_ledger_run AS r
WHERE r.workflow_name = N'test-ledger';

RAISERROR(N'ALL CASES PASSED', 0, 1) WITH NOWAIT;

GO
