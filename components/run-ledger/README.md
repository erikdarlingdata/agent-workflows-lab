# run-ledger

Records each workflow run and each step that changes something, and tells a retried step that its effect is already done.

| Field | Value |
|---|---|
| Kind | Fixed step. |
| Input | Procedure parameters: `run_ledger_start_run(@workflow_name, @run_key, @scheduled_for, @started_by)`, `run_ledger_finish_run(@run_key, @run_status)`, `run_ledger_begin_step(@run_key, @step_name, @effect_key, @stale_after_seconds, @take_over_stale, @decision OUTPUT, @attempts OUTPUT)`, `run_ledger_finish_step(@run_key, @effect_key, @attempt, @step_status)`, `run_ledger_read_runs(@workflow_name, @window_start, @window_end, @as_json)`. A time you pass is a `datetimeoffset`, so it carries its offset. `@started_by` is `schedule` (the default), `manual` or `retry`. |
| Output | Every procedure returns a result with a `status` word. `start_run`, `finish_run`, `begin_step` and `finish_step` return one row with `status` set to `ok`. `start_run` adds `decision` (`started`, `restarted`, `resumed` or `already_succeeded`, and `restarted` is the answer for a run that ended as `failed` or `incomplete`) and `started_by`. `begin_step` adds `decision` (`go`, `already_done`, `in_progress` or `stale`) and `attempts` (the number to give `finish_step`). `finish_run` and `finish_step` add `changed`, which is 1 when the call ended the run or claim. Every time in a row is a `datetimeoffset(3)` with the offset `+00:00`. `read_runs` returns a JSON object `{"status":"ok","runs":[...]}` with `@as_json = 1`, or rows with `status` in front. |
| Status words | `ok` when the procedure did its job. `read_runs` also returns `empty` when the window holds no run, which is a true negative: `{"status":"empty","runs":[]}`, or one row with `status` set to `empty`. Any error is a no-go: the procedures raise their own errors, with a number from 50010 to 50050 and no result row, and the engine or the driver can raise others (2627 for a key that is taken, 1205 for a deadlock victim, a command timeout, a lost connection). A caller treats every error as "do not run the effect". A call that finds nothing to do is still an answer (`already_done`, `already_succeeded`). |
| Changes | The two ledger tables, `run_ledger_run` and `run_ledger_step`. `run_key` makes a second `start_run` and `finish_run` safe. `effect_key` makes a second `begin_step` and `finish_step` safe. `read_runs` changes nothing. |
| Permissions | `install.sql` creates two roles. `run_ledger_writer` has `EXECUTE` on all five procedures, for the engine's login. `run_ledger_reader` has `EXECUTE` on `run_ledger_read_runs` alone, for a check that only reads runs. Add a user to a role with `ALTER ROLE run_ledger_writer ADD MEMBER <user>`. The procedures and tables share the owner `dbo`, so neither role needs a table permission, and a reader that runs `start_run` or selects from a table gets error 229. To install: `CREATE TABLE`, `CREATE PROCEDURE` and `CREATE ROLE` in the database, `ALTER` on schema `dbo` (because `CREATE OR ALTER` and `CREATE INDEX` need it), and the right to grant `EXECUTE` on the procedures. A member of `db_owner` has all of these. |
| Time limit | None of its own. Each call is a few statements. A caller that waits more than a few seconds for `begin_step` is waiting behind another caller that holds the same effect key, so set a command timeout and treat a timeout as "do not run the effect". |
| Test | Make the test database once: `CREATE DATABASE AgentWorkflowsLab;`. Then `sqlcmd -S <server> -d AgentWorkflowsLab -E -b -i components/run-ledger/install.sql -i components/run-ledger/test.sql` and `python components/run-ledger/test_race.py --server <server>`. The first catches a retried step that repeats its effect, a check that passes on a missing value, a claim lost under `IMPLICIT_TRANSACTIONS`, a role with too many or too few rights, and the rest of the cases. The second catches two callers that both get `go`, and it shows that the callers overlap. Each round runs a gate session that holds a shared table lock on `dbo.run_ledger_step` until every caller is waiting on it, which it counts in `sys.dm_exec_requests` (a request counts when it is blocked by the gate, or by another counted request), and then commits, so all callers are released together. A round where fewer callers than that were blocked fails and says how many, so a pass means the calls overlapped. A procedure that reads a claim and then writes it without a recheck fails every round, with no wait between its read and its write. The login that runs `test_race.py` needs `VIEW SERVER STATE`. The test deletes the rows of its workflow, `test-race`, before the first round and after the last. Both scripts refuse any database not named `AgentWorkflowsLab`. `test.sql` makes and drops two users without a login, so the account that runs it must be a member of `db_owner` in the test database. `test_race.py` needs Python 3.10 or later, and `sqlcmd` on the PATH or a command of your own for another driver (`--runner`, see the top of the script). It takes the server from `--server` or the environment variable `RUN_LEDGER_SERVER`. For SQL authentication it reads the password from the environment variable `SQLCMDPASSWORD`, which `sqlcmd` reads itself, so leave `-P` out of the runner string. A backslash in a server name, as in `host\instance`, must be doubled in a `--runner` string (`host\\instance`), because the string is split like a shell command line and a single backslash is dropped. |

## Lesson

A retry that repeats an effect cost the most of any lesson from the field. When an engine stops in the middle of a step, nothing finishes that step, and a retry runs it from the start. If the step sent a message, moved a file or wrote a row, it does that again. A step that changes something must be safe to run a second time, and the only way to be safe is a record, outside the engine, of which effects are done.

Three details decide whether that record works:

- The record is keyed by the effect, for example `send-report:2026-12-05`, and never by the run. A retry is often a new run with a new run key, and it must find the earlier run's work.
- The check and the claim are one atomic act. If two callers each look and then each write, both see "not done". Here the primary key of the step table is the effect key, so the table itself holds one claim for each effect, and the procedure takes a range lock so that racing callers queue.
- A step that was killed after it began is not "not done". The effect may have happened. The ledger never answers `go` for it on its own. It answers `in_progress`, and later `stale`, and a person or a flag decides.

## Use

Install once, in the database that holds the ledger. The script is safe to run again.

```
sqlcmd -S <server> -d <database> -E -b -i components/run-ledger/install.sql
```

The stops (error 50060 and the others) end the install only when `sqlcmd` runs with `-b`. Without it the error prints, `sqlcmd` exits 0 and the later batches run.

All times are stored as UTC. A time you pass in is a `datetimeoffset`, and the ledger converts it to UTC, so give the offset: `2026-12-05T09:00:00+02:00` is stored as `07:00` UTC. A value with no offset is taken as UTC, with no error, so a caller that has a local time must add its offset. A time that comes back always has the offset `+00:00`. SQL Server 2016 SP1 or later (`CREATE OR ALTER` needs SP1, and the JSON output needs 2016).

### How an engine calls it

The engine runs these calls as steps, with any client that can run a stored procedure and read one result row. A step that changes something is wrapped like this:

1. First step of the workflow: `EXECUTE dbo.run_ledger_start_run @workflow_name = N'morning-check', @run_key = N'<the id the engine gives this run>', @scheduled_for = '20261205 07:00:00 +00:00';`. Add `@started_by = 'manual'` for a run that a person started, or `'retry'` for a run that the engine started again. Read `decision`. For `started`, `restarted` or `resumed`, carry on. For `already_succeeded`, this run key already ended as succeeded, so the work is done: end the workflow without running any step, and do not call `finish_run` again.
2. Before each step that changes something: `EXECUTE dbo.run_ledger_begin_step @run_key = N'<run id>', @step_name = N'send-report', @effect_key = N'send-report:2026-12-05';`
3. Run the effect only when `decision` is `go`. For `already_done`, skip it and carry on, because an earlier call did it. For `in_progress`, `stale` or any error, stop the step and raise the problem, and do not run the effect. Keep `attempts` from the result row. A T-SQL caller reads it from `@attempts OUTPUT` instead, together with `@decision OUTPUT`.
4. After the effect: `EXECUTE dbo.run_ledger_finish_step @run_key = N'<run id>', @effect_key = N'send-report:2026-12-05', @attempt = <attempts from step 2>;`. The attempt number is what stops an old attempt, after a stale take over, from ending the claim of the new one. Pass `@step_status = 'failed'` only in the case below.
5. Last step of the workflow: `EXECUTE dbo.run_ledger_finish_run @run_key = N'<run id>';`. If the workflow failed, pass `@run_status = 'failed'`. If it finished and its report went out but some of its checks did not run, pass `@run_status = 'incomplete'`. It takes the same rules as `succeeded`: no started step, and no other end status after it. A retry of an `incomplete` run opens it again, because a retry may build the whole list.

An engine that connects with a SQL login gives the password to the `sqlcmd` process in its environment (`SQLCMDPASSWORD`), never as an argument. The ODBC `sqlcmd` reads `SQLCMDPASSWORD`. The Go `sqlcmd` (v1.9.0) reads it too when it has no saved configuration. On a machine whose Go `sqlcmd` had a saved configuration with a current context that holds a SQL user, the call with `-S`, `-U` and `SQLCMDPASSWORD` in the environment failed with `Login failed for user`, and the same call with no saved configuration succeeded. The ODBC `sqlcmd` worked on that machine with the same environment, so name the ODBC `sqlcmd` when the Go one has a saved configuration.

The run key is the engine's own id for this run, such as its execution id. It is never a date key such as `morning-check:2026-12-05`. A second run on the same day must be a second run with its own key. With a date key the second start gets `resumed` or `already_succeeded`, the ledger shows one run, and a run that ran twice is hidden. The date belongs in the effect key and in `@scheduled_for`.

Example, a retry after a crash. The first attempt:

```
EXECUTE dbo.run_ledger_begin_step @run_key = N'run-100', @step_name = N'send-report', @effect_key = N'send-report:2026-12-05';
```

| status | decision | effect_key | holder_run_key | holder_step_name | started_at | finished_at | attempts |
|---|---|---|---|---|---|---|---|
| ok | go | send-report:2026-12-05 | run-100 | send-report | 2026-12-05 07:00:04.120 +00:00 | NULL | 1 |

The step sends the report and calls `finish_step`. The engine's retry runs as `run-101` and calls `begin_step` again with the same effect key:

| status | decision | effect_key | holder_run_key | holder_step_name | started_at | finished_at | attempts |
|---|---|---|---|---|---|---|---|
| ok | already_done | send-report:2026-12-05 | run-100 | send-report | 2026-12-05 07:00:04.120 +00:00 | 2026-12-05 07:00:05.380 +00:00 | 1 |

The retry skips the send.

### When to use `failed`

`finish_step` with `@step_status = 'failed'` frees the claim, and the next caller gets `go`. So use `failed` only for an effect that surely did not happen, for example the target refused the request before it did anything.

After a timeout, a lost connection or any outcome you do not know, do not call `finish_step` at all. The far side may have acted, and the caller only saw an error: the mail went out but the call timed out. If that is marked `failed`, the next caller gets `go` and sends again. Leave the claim `started`. It answers `in_progress`, and after its stale limit `stale`, and a person or a flag decides.

- Where the target takes a key, pass the effect key to it, for example a unique key on the row that the step writes, or an idempotency key on a request. Then a second run of the effect is harmless, and that is what makes `@take_over_stale = 1` safe.
- A person clears a stale claim like this. Take `holder_run_key` and `attempts` from the `stale` row of `begin_step`. Check the effect on the target. Then call `finish_step` with `@run_key` set to `holder_run_key`, `@attempt` set to `attempts`, and `@step_status` set to `finished` when the effect happened or `failed` when it surely did not.
- The ledger has no `unknown` status, on purpose. A claim that nobody ended is the unknown state.

### The effect key

The effect key names the effect, and it is the same in every retry of it. It must hold whatever makes the effect unique, such as the date for a daily report, and never the run key or the time of the call. A key is compared as exact characters, up to 400 characters (a run key up to 200, a step or workflow name up to 128), and a longer one is an error and is never cut short. Trailing spaces are ignored, so `a` and `a ` are the same key. A key that is too general (`send-report`) blocks every later run. A key that is too specific (one that holds the run key) never matches, and the ledger protects nothing.

An approval gate can use the same call. A request that may be used once is marked used by calling `begin_step` before the action, with the request id in the effect key, for example `@effect_key = N'approval-used:<request id>'`. `go` means the approval was not used and now is. `already_done` means it was used, after the first user called `finish_step`. `in_progress` and `stale` mean another caller holds it. Only `go` may act, so the check and the mark are one atomic act.

### Decisions of `begin_step`

| decision | Meaning | The caller |
|---|---|---|
| `go` | The caller holds the claim. This is the first call, or the claim ended as `failed`, or it was stale and the caller passed `@take_over_stale = 1`. | Does the effect, then `finish_step`. |
| `already_done` | An earlier call finished this effect. | Skips the effect. |
| `in_progress` | Another caller holds a claim that began less than its stale limit ago. | Does not run the effect. |
| `stale` | A claim began more than its stale limit ago and never ended. The step was probably killed, and the effect may or may not have happened. | Does not run the effect. A person checks the effect. If the effect is safe to repeat, for example a write with a unique key, the caller passes `@take_over_stale = 1`. |

The stale limit belongs to the claim. The call that gets `go` stores its `@stale_after_seconds` (default 3600) with the claim, and every later caller is judged by that stored limit, whatever it passes. A retry that passes a shorter limit cannot take over a long effect that is still running. A take over stores the limit of the caller that took it.

Call `begin_step` outside a transaction of your own. The claim is a committed row, and a transaction that rolls back takes the claim with it. A call inside a transaction raises 50033 and claims nothing. A session with `IMPLICIT_TRANSACTIONS ON` and no open transaction is fine, because each write procedure turns that setting off for its own statements, so the claim and the end of a claim commit on their own, and the setting is back when the procedure returns. A T-SQL caller cannot use `INSERT ... EXECUTE`, which runs the procedure inside a transaction, and reads the decision from `@decision OUTPUT` and the attempt number from `@attempts OUTPUT` instead. `@attempts` is NULL unless the decision is `go`.

### Errors

| Number | Raised by | Meaning |
|---|---|---|
| 50010 to 50012 | `start_run` | A name or key is missing or too long, the run key belongs to another workflow, or `@started_by` is not `schedule`, `manual` or `retry`. |
| 50020 to 50023 | `finish_run` | Bad status (only the lower-case words succeeded, failed and incomplete, with no trailing blank), no such run, the run has a started step (so it cannot end as succeeded or incomplete), or it already ended with another status. |
| 50030 to 50033 | `begin_step` | A key is missing or too long, a limit is bad, the run is not started or already ended, or the call is inside a transaction (50033). |
| 50040 to 50042 | `finish_step` | A key, the attempt or the status is missing or bad, no such claim, or this attempt does not hold the claim, or the claim ended with another status. |
| 50050 | `read_runs` | The window is empty, backwards or NULL, `@as_json` is NULL, or the workflow name is too long. |
| 50060 | `install.sql` | `ck_run_ledger_run_status` exists but is not a CHECK on `status` alone (it reads another column, or sits on another table in `dbo`). With `-b` the install changed nothing. On a first install a CHECK of that name on another table in `dbo` fails the `CREATE TABLE` first, with error 2714, and with `-b` nothing is made. A CHECK of that name in another schema is left alone and the standard CHECK is added beside it. |

### Run record

`dbo.run_ledger_run` holds one row for each run: `run_key`, `workflow_name`, `scheduled_for` (the time the schedule meant the run to start, NULL for a manual run), `started_at`, `finished_at`, `status` (`running`, `succeeded`, `failed` or `incomplete`), `attempts` and `started_by` (`schedule`, `manual` or `retry`). A run that is still `running` has no `finished_at`. A run that failed or ended as `incomplete` and was started again with the same key goes back to `running`, and `started_at` and `started_by` stay those of the first start.

`dbo.run_ledger_step` holds one row for each effect key: `effect_key`, `run_key` and `step_name` of the latest attempt, `started_at`, `finished_at`, `status` (`started`, `finished` or `failed`), `attempts` and `stale_after_seconds` (the stale limit of the claim). A retry in a new run key takes over the row, so the row names the latest run, and `attempts` counts every attempt.

### Installing over a table that has a status CHECK of its own

`install.sql` can run again on any ledger. It finds the CHECK on `status` by what it reads, drops one that lacks `incomplete`, and leaves a table whose status CHECK is the standard one, enabled and trusted, as it is.

- A CHECK named `ck_run_ledger_run_status` on `status` alone whose text is not the standard text is dropped, and the standard one is added under that name, unless another status CHECK has the standard text (then none is added). A CHECK of that name that reads another column too, or that sits on another table in `dbo`, is not dropped: the install stops with error 50060 before it changes anything, and the message names it. Rename or drop it, then install again. A CHECK of that name in another schema is left alone and the standard CHECK is added beside it.
- A `NOT FOR REPLICATION` status CHECK is never trusted, because `WITH CHECK` cannot make it so. The install enables it when it is disabled and does nothing more to it, unless it lacks `incomplete` (under any name) or sits under the standard name with text that is not the standard text: either one is dropped like any other, and the standard CHECK is added without `NOT FOR REPLICATION`. A `NOT FOR REPLICATION` CHECK with the standard text that was enabled `WITH NOCHECK` over a stored bad row is left as it is, and the install says nothing. New bad rows are still refused.

### How a reader outside the engine reads the ledger

A check that runs outside the engine, such as an alarm for runs that did not happen, calls `read_runs`. It needs no table permission, and a user in `run_ledger_reader` can call it.

```
EXECUTE dbo.run_ledger_read_runs
    @workflow_name = N'morning-check',
    @window_start = '20261204 00:00:00 +00:00',
    @window_end = '20261206 00:00:00 +00:00',
    @as_json = 1;
```

The result is one column, `result`, with a JSON object. `runs` is ordered by `scheduled_for`, then `started_at`, then `run_key`:

```
{"status":"ok","runs":[{"workflow":"morning-check","run_key":"run-100","started_by":"schedule","scheduled_for":"2026-12-05T07:00:00.000+00:00","started_at":"2026-12-05T07:00:03.510+00:00","finished_at":null,"status":"running","attempts":1,"open_step":"send-report","steps":[{"step_name":"collect","step_status":"finished","finished_at":"2026-12-05T07:00:04.200+00:00"}]}]}
```

- Every time is ISO 8601 with the offset `+00:00` and always three digits of milliseconds, so the reader never guesses the clock. The window comes in as `datetimeoffset` and is converted to UTC.
- A key with no value is present and null. `finished_at` is null while the run is `running`. `open_step` names the step that began and never ended, which shows where a killed run stopped.
- `started_by` says why the run began: `schedule`, `manual` or `retry`.
- `steps` lists the steps of the run that ended as `finished`, oldest `finished_at` first, each with `step_name`, `step_status` and `finished_at`. It is `[]` when no step finished. A step that failed or never ended is not in it. A reader that must know whether a step happened, such as an alarm for a report that was never sent, looks for its `step_name` here. A step row belongs to the latest run that claimed its effect key, so a step that a retry took over is listed under the retry.
- A run is in the window when its `scheduled_for` is in the window or its `started_at` is in the window. So a run that was scheduled before the window and started late, inside it, is read in the window it started in, which is how a reader finds a run that began after its deadline. A manual run has no `scheduled_for`, so only its `started_at` counts. A run comes back once, even when both of its times are in the window, and a run that was scheduled and started before the window is not in it. A reader that judges a scheduled time must read the window that holds the run's start as well as the window that holds its schedule time, and the same run can come back in two windows, once by each time. The window includes `@window_start` and leaves out `@window_end`, so a run at exactly `@window_end` is in the next window.
- The order is `scheduled_for`, `started_at`, then `run_key` as the last key, so two runs with the same times always come back in the same order. A manual run (no `scheduled_for`) sorts before the scheduled runs, so the list is not strictly oldest first when manual runs are in the window.
- A window with no runs is `{"status":"empty","runs":[]}`. That is a true answer only when the ledger is installed and the window is right, so a reader must also compare against its own schedule. A run that never started leaves no row, and the ledger cannot say that the run was expected. Any error is "could not check", never a quiet night.
- With `@as_json = 0` the same columns come back as rows, with `status` (`ok`, or `empty` for one row with every other column NULL) in front and the status of the run as `run_status`. `steps` is the same array as JSON text.

## What it cannot catch

- A step that does its effect and is killed before `finish_step` leaves a `started` claim. The ledger holds it as `in_progress`, then `stale`, and never runs it again by itself. That is the safe choice for an effect that is not safe to repeat. It also means a person must clear the claim, or the caller must pass `@take_over_stale = 1`.
- The ledger knows only the effects that a step records. An effect with no `begin_step` call is invisible to it.
- A run that never started leaves no row. The ledger cannot report it, and the check for that is `missed-run-alarm`, which compares the ledger to a schedule.
- Another process that writes to the target of the effect, and does not use the ledger, can repeat it.
- A run that ends at the same moment that a parallel branch begins a step can end as `succeeded` with a step that began just after. `finish_run` holds a range lock on the steps of the run while it checks, so the other order, a step that began first, is caught (error 50022). The step that begins in the gap is not, because `begin_step` checks that the run is running in a statement of its own.
- The ledger says nothing about the schedule. The expected run times are not stored in it.
