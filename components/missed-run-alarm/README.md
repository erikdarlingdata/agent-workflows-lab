# missed-run-alarm

Makes a scheduled run that did not start, did not finish, failed, ended incomplete (a gap in its list of findings or its finding history), finished late or ran twice loud, and a run at a time that its schedule does not have, from outside the engine that runs it.

| Field | Value |
|---|---|
| Kind | Check. |
| Input | One JSON document on standard input, or the path of a JSON file as the only argument: the period to check, the schedules, the run records, and any error from reading the run records. The run records are the `runs` array that `run-ledger` returns from `run_ledger_read_runs`, with no renames. "Input" below lists the fields. |
| Output | One JSON document on standard output: `status`, `continue`, `alarm`, one entry for each scheduled time that the check judged, and one alarm for each problem. The exit code is `0` only when `continue` is `true`. |
| Status words | `empty`: the check judged every time whose deadline fell in the period and found no problem, or no deadline fell in the period. `ok`: the check judged the period and found at least one alarm. `unavailable`: the run records could not be read, of every workflow or of one. The alarms of the workflows that were read are still listed. `precondition`: the input is not valid or holds no schedule, so nothing was checked. `error`: the check itself failed. `continue` is `true` only with `empty`, and `alarm` is `true` with every other status. |
| Changes | Nothing. |
| Permissions | None. It reads its input and writes standard output. It opens no database, file or network connection. |
| Time limit | None of its own. It does no I/O beyond reading its input and writing standard output, so the limit of the scheduler that runs it applies. The scheduler must treat a timeout, a crash or any exit code other than `0` as an alarm. |
| Test | `python components/missed-run-alarm/test_alarm.py`. It runs the 63 cases in `cases/`, two days of back-to-back hourly checks that must judge each scheduled time once, a time whose deadline falls in the next check's period too, ten back-to-back hourly checks with stray runs that must raise each `unmatched_run` once, and the command line rules. Then it plants 61 known defects one at a time, such as "a time is checked only when the time itself is in the period", "a run whose status is succeeded or failed counts as finished", "a success hides a run that has not finished" and "a run scheduled for a time its schedule does not have raises no alarm". It fails if any case gives the wrong result, if the folder does not hold the pinned number of cases, if a planted defect passes every check, if the back-to-back checks alone pass "a time still pending at one check is never judged again", if the back-to-back checks with stray runs alone pass one of the four edges of the first-start rule, such as "an unmatched time whose first start is as_of is left for the next check", or if `cases/unmatched-run-starts-after-its-deadline.json` alone passes "an unmatched time is judged by its deadline, so a run that starts after the deadline raises no alarm". |

## Lesson

Missed schedules are quiet. A nightly run that did not fire was noticed only when its output was needed. A missing report looks the same as a late one, and nobody asks about a report that never arrived.

A workflow cannot report its own missing run, because a run that never started runs no step. An engine that is down runs no step either, and an engine that marks a crashed run only at its next start leaves that run looking as if it is still going. So this check runs somewhere else, from a scheduler that is not the workflow's engine, such as the task scheduler of the operating system or the job scheduler of the database server. It judges each scheduled time once, by the first check after the time's deadline. These are the ways a scheduled run goes quiet, and each one raises an alarm:

- `missed`: no run started for the scheduled time. This covers a run that stopped before it wrote its first record too.
- `did_not_finish`: a run for the time has no finish time after the deadline, whatever its status says. This holds when another run for the time succeeded too, because the run that is still going can do the work a second time.
- `failed`: every run for the time finished as failed. A failed attempt followed by a retry that succeeded in time is fine.
- `incomplete`: no run for the time succeeded and at least one ended as `incomplete`, which means it finished and its report went out, but its list of findings or its finding history has a gap, and the report says which. The message names the latest run that ended `incomplete` and its finish time: "the run for <time> finished at <time> (<run key>), but it ended incomplete: its list of findings or its finding history has a gap, and the report says which". A run that ended `incomplete` beside a failed run gives `incomplete`, not `failed`, because a report went out. A run that succeeded for the same time still wins, so the time is `ok` or `late`, and a run that has not finished still gives `did_not_finish` (#418).
- `late`: the first run that succeeded finished after the deadline.
- `ran_twice`: two scheduled runs succeeded for one time, so the work may have been done twice. A manual run never counts here.
- `schedule_off`: the schedule is switched off in the engine, and no pause covers it.
- `unmatched_run`: a run is scheduled for a time that its schedule does not have, so the engine and the list disagree. It raises the alarm whether it succeeded, failed or is still running. "An unmatched run" below says which check raises it.

The check judges every time whose deadline falls in the period, not only the newest, so a missed night is still loud the morning after the next good run. Run records that cannot be read and a crash of the check are loud too.

## Input

| Field | Required | Meaning |
|---|---|---|
| `check_from` | Yes | The start of the period, as an ISO 8601 time with a UTC offset, such as `2026-01-14T12:00:00Z`. A scheduled time is judged when its deadline is after `check_from` and at or before `judge_until`, which is `as_of` when the input has none. "Use" says how to set it. |
| `as_of` | Yes | The time the run records were read, taken after the read returns. |
| `judge_until` | No | The end of the times that are judged, as an ISO 8601 time with a UTC offset. A scheduled time is judged when its deadline is after `check_from` and at or before `judge_until`, and an unmatched time when its first start is. After `check_from` and not after `as_of`. Without it the end is `as_of`. A check that reads the ledger sends the time before its first read call: a run that finishes during the read is not in the records, and a deadline between that time and `as_of` would read as a run that did not finish. The next check starts at that time and judges it with the run in the records. |
| `schedules` | Yes | One entry for each workflow, as in "A schedule" below. The list is kept outside the engine, in a file next to the check or in a table, and changed only by a person. Only `enabled` is copied from the engine. A workflow deleted in the engine, or with its schedule removed there, stays on the list and stays loud. |
| `runs` | Yes | One entry for each run, as in "A run record" below. Send an empty list when the read worked and found no run. |
| `read_error` | No | `null` when the run records were read. Any other value, a blank string too, is the error from reading them, and the check returns `unavailable` and judges nothing. |
| `workflow_read_errors` | No | An object from a workflow name to the error from reading that workflow's records, for a reader that reads each workflow on its own. A `null` value means that the read worked. A workflow with an error is not judged and is listed in `unread_workflows`, the status is `unavailable`, and the alarms of the other workflows are still listed. A name that has no schedule is `precondition`. |

### A schedule

| Field | Required | Meaning |
|---|---|---|
| `workflow` | Yes | The name the run records use, byte for byte. |
| `daily_at` | Yes | The local times of day, such as `["07:00", "19:00"]`. |
| `utc_offset` | Yes | A fixed offset, such as `-05:00` or `Z`. "What the check does not catch" says what a daylight saving change does. |
| `due_within_seconds` | Yes | How long after the scheduled time the run must have finished. It may not be longer than the shortest gap between two of the workflow's times, counted as if it ran every day, because one run could then count for two times. |
| `enabled` | Yes | `true` or `false`, copied from the engine. |
| `weekdays` | No | The local days the schedule runs on, from `mon`, `tue`, `wed`, `thu`, `fri`, `sat` and `sun`. Missing or `null` means every day. |
| `active_from` | No | A time with an offset. No run is expected before it, so a workflow added today is not `missed` on the days before. |
| `paused_until` | No | A time with an offset, for a planned pause. No run is expected before it, a switched-off schedule raises no `schedule_off` until then, and the schedule is listed in `paused` until then. |
| `pause_reason` | No | Text, shown in `paused`. |

A time for which no run is expected (the schedule is switched off, not active yet, or paused) is judged only when a run counts for it. So a run that hangs or fails stays loud after its schedule is switched off.

### A run record

Each record is one element of the `runs` array that `run_ledger_read_runs` returns with `@as_json = 1`, as it is. Another store can send the same fields.

| Field | Required | Meaning |
|---|---|---|
| `workflow` | Yes | The name in `schedules`. |
| `run_key` | Yes | The key of the run. The same `workflow` and `run_key` twice is a broken read, so it is `precondition`, with both places in the message. |
| `scheduled_for` | No | The scheduled time the run is for. A run with a time counts for that time only. A time that is not one of the schedule's times counts for none: the run is listed in `unmatched_runs` and raises `unmatched_run`, as "An unmatched run" says. `null` is a manual run: it counts for the latest scheduled time at or before its start, and never toward `ran_twice`. A record with no `scheduled_for` key counts by its start the same way, as a scheduled run. |
| `started_at` | Yes | When the run started. |
| `finished_at` | Yes | When the run ended, `null` until then. A run counts as finished by this field alone. |
| `status` | Yes | The state of the run: `running`, `succeeded`, `failed` or `incomplete`. It is the run's own state and not a status word of this check. A record with a `finished_at` is `succeeded`, `failed` or `incomplete`. A record with `finished_at` `null` has not finished, whatever `status` says. |
| `attempts` | No | How many times the run key started. The `failed` message counts them. |
| `open_step` | No | The step that began and did not end. The `did_not_finish` message names it, such as "stopped in send-report". |

`succeeded` is best written by the workflow's own last step after the report goes out, as `run_ledger_finish_run` does when it is the last step, and never copied from the engine's status of the run: an engine can mark a run as succeeded when the time limit of a wait step ran out. A run that the engine marked as crashed is sent with `finished_at` `null`, because the mark is not a finish time. The run ledger keeps such a run `running` with no finish time, so it reads as `did_not_finish`.

A run that finishes at its deadline exactly is on time. Times need a UTC offset. A time with no offset reads as UTC on one computer and local time on another, which moves a run to another scheduled time, so the check returns `precondition` for it. A run record that starts or finishes after `as_of`, or finishes before it starts, means that the clocks disagree or `as_of` is wrong, so it is `precondition` too.

### An unmatched run

A run whose `scheduled_for` is not one of its schedule's times is an unmatched run. A run whose `scheduled_for` falls on a day that `weekdays` leaves out is one too. It counts for no time, and every check that reads it lists it in `unmatched_runs`. It raises `unmatched_run` whether it succeeded, failed or is still running, because the engine runs the workflow at a time that the list does not have.

It is judged once, by the check whose period holds the first start of its runs, after `check_from` and at or before `as_of`. A scheduled time is judged by its deadline, but an unmatched time is not. A run can start after the deadline that its `scheduled_for` gives, for example when the engine is busy, and then after the check whose period holds that deadline, so that check has no record of it. Every later check has a `check_from` at or after the deadline, so a rule by the deadline raises nothing. Each start falls in exactly one period of back-to-back checks, so they raise the alarm once. The checks in "Use" overlap by the few seconds of their reads, so a start in those seconds can raise it twice. `cases/unmatched-run-starts-after-its-deadline.json` pins the late start. A later check raises nothing and puts a line in `messages` that names the first start, so back-to-back checks list the run every time. A second run for the same `scheduled_for` that starts after the first run has left the read window raises the alarm again, because that check reads only the second run. The repeat loses nothing, and a sender can skip it by `code`, `workflow` and `scheduled_for`, as "Use" says.

Two or more unmatched runs for one `scheduled_for` give one `unmatched_run` for that time, as two runs for a listed time give one `ran_twice`, and its message names every run key. Every run is still listed in `unmatched_runs`. `cases/unmatched-run-two-at-one-time.json` pins this.

`enabled`, `active_from` and `paused_until` do not quiet an unmatched run. They say when a run is expected, and a run that exists stays loud, as a run that counts for a time that is not expected does. The message names the runs, their `scheduled_for` and the schedule's `daily_at`, `utc_offset` and `weekdays`.

## Output

| Field | Meaning |
|---|---|
| `status` | The status word: `empty`, `ok`, `unavailable`, `precondition` or `error`, as in the table at the top. |
| `continue` | `true` only when `status` is `empty`. A step that reads the JSON goes on only when it is `true`. |
| `alarm` | `true` for every status but `empty`. |
| `check_from`, `as_of` | The period, in UTC. |
| `occurrences` | One entry for each time that the check judged: `workflow`, `scheduled_for`, `due_by`, `state` (`ok` or an alarm code), `expected` (`false` for a time of a schedule that is switched off, not active yet or paused) and the `runs` that count for it, by `run_key`. |
| `alarms` | One entry for each problem: `code`, `workflow`, `scheduled_for` (the run's `scheduled_for` for `unmatched_run`, `null` for `schedule_off`) and `message`. |
| `paused` | `workflow`, `paused_until` and `pause_reason` of each schedule whose pause holds at `as_of`. |
| `unread_workflows` | The workflows whose run records could not be read. |
| `unmatched_runs` | `workflow`, `run_key` and `scheduled_for` of each run whose `scheduled_for` is not one of its schedule's times, whether or not this check raises its `unmatched_run`. |
| `unexpected_workflows` | Workflows that have runs but no schedule. A name here often means the schedule spells it differently from the run records. |
| `messages` | One line for each alarm or input problem, with the measured values, one line for each unmatched time whose first start is before the period, and a line when no time was judged. |

## What the check does not catch

- A change to or from daylight saving time. The offset is fixed, so after a change each run starts an hour off its scheduled time until a person changes `utc_offset`. Take a daily 07:00 schedule at `-05:00`, with the engine on local time, after the spring change, so that each run starts at 07:00 `-04:00`, an hour before its time:
  - With `scheduled_for`, as the run ledger sends: no run counts for any time from the change. Each such time reads `missed`, and each run is listed in `unmatched_runs` with the hour it was scheduled for and raises `unmatched_run`. `cases/dst-with-scheduled-for.json` pins this.
  - With no `scheduled_for`: each run counts for the time the day before. With back-to-back checks, each time from the change reads `missed`, because its run starts after the check that judges it. One check over the two days around the change reads `ran_twice` for the day before and `late` for the day of the change (`cases/dst-by-start-time.json`). With a deadline that is longer than the gap minus an hour, such as `86400` for a daily schedule, the day before the change reads `ran_twice` once, and every later day reads `ok`, because each run is on time for the day before. That is the one quiet result. Send `scheduled_for`, or keep the deadline shorter than that.
  - After the autumn change each run starts an hour after its time. With `scheduled_for` the result is the same as in spring. With no `scheduled_for` the run counts for its own time an hour late, and reads `missed`, `did_not_finish` or `late` by when the judging check runs, or `ok` when the deadline allows the hour.
- A record with no `scheduled_for` that starts after the next scheduled time counts for that later time: the earlier one reads `missed`, and the later one `ran_twice`. A record with `scheduled_for` counts for its own time.
- A run that starts after the check that judges its time. A time is judged once, so a second run that starts after that check is never seen, and neither is a manual run after a `missed` time.
- A schedule that did not fire on a day when someone ran the workflow by hand before the deadline. The manual run makes the time `ok`. The next day with no hand run reads `missed`.
- A `check_from` later than the previous check's `as_of`. The times whose deadlines fall between the two are never judged, and nothing says so.
- A run that succeeded and did the wrong thing. The other checks of the workflow cover what a run found.
- Two live schedules for one workflow on one ledger. The check picks the runs of a workflow by its name alone, and the engines of this lab all name their runs `morning-check`, so two engines that both run the schedule give `ran_twice` every day, and a trigger that broke in one engine reads `ok` because the other one ran. Keep one live schedule for each workflow on each ledger.
- The check itself not running. Run it from a scheduler whose own failures already reach someone, not from the engine that it watches.

## Use

A scheduler that is not the workflow's engine runs the check, for example every hour, and alerts someone through its own path on any exit code other than `0`. A step that reads the JSON goes on only when `continue` is `true`. A step before the check builds the input:

- `check_from` is the time taken just before the first read call of the previous check, not its `as_of`, kept in a file next to the check. A run of a workflow that was read early can start during the later calls, before `as_of`. The previous check did not read it, and to a check that starts from that `as_of` the start is before its period, so no check would raise its `unmatched_run`. The overlap judges a few times twice, which repeats an alarm but loses nothing.
- `schedules` comes from the list kept outside the engine, with `enabled` copied from the engine.
- The runs come from `run_ledger_read_runs` with `@as_json = 1`, one call for each workflow in `schedules`, with the `runs` arrays joined. The read must return a run when its `scheduled_for` or its `started_at` is in the window. An unmatched run is judged by its first start, so a run that starts in the period must be read whatever its `scheduled_for` is, a time before or after the window. `@window_start` is `check_from` minus the longest `due_within_seconds`, in UTC, so that the runs of every time that can be judged are read. `@window_end` is any time after the read, such as the current time plus one hour.
- `as_of` is the time taken after the last call returns, so no record that was read is newer than it.
- `judge_until` is the time taken just before the first read call, the same time that the next check uses as its `check_from`. A run that finishes after a workflow was read is not in the records, so a deadline after `judge_until` is left for the next check, and the checks still judge each time once.
- The call returns `{"status": "ok", "runs": [...]}`, or `{"status": "empty", "runs": []}` when the window holds no run. Both are a read that worked: put `runs` in the input as it is. Any other result is a failed read: an error (such as 50050), a lost connection, a timeout, text that is not one JSON object, or a `status` other than `ok` or `empty`. A failed call sets `workflow_read_errors` for its workflow, and a failure to reach the ledger at all sets `read_error`. A failed read never becomes `"runs": []`, which reads as a missed run for every time that is due.
- Read the whole JSON value. `sqlcmd` cuts long text columns unless it runs with `-y 0`, and a cut array is a failed read, not a short list.

A sender that keeps the alarms it sent can skip one that it already sent by `code`, `workflow` and `scheduled_for`. `schedule_off` has `scheduled_for` `null`, so that key sends it once. A planned pause goes in `paused_until`.

```
python components/missed-run-alarm/alarm.py runs.json
```

In this `runs.json`, the hourly check after 12:00Z finds the 07:00 run still going, as the run ledger returns it:

```json
{
  "check_from": "2026-01-14T12:00:00Z",
  "as_of": "2026-01-14T13:00:01Z",
  "schedules": [
    {"workflow": "morning-check", "daily_at": ["07:00"], "utc_offset": "-05:00", "due_within_seconds": 1800, "enabled": true}
  ],
  "runs": [
    {"workflow": "morning-check", "run_key": "run-14", "scheduled_for": "2026-01-14T12:00:00.000+00:00", "started_at": "2026-01-14T12:00:03.510+00:00", "finished_at": null, "status": "running", "attempts": 1, "open_step": "send-report"}
  ],
  "read_error": null
}
```

The check exits with `1` and writes:

```json
{
  "status": "ok",
  "continue": false,
  "alarm": true,
  "check_from": "2026-01-14T12:00:00Z",
  "as_of": "2026-01-14T13:00:01Z",
  "occurrences": [
    {
      "workflow": "morning-check",
      "scheduled_for": "2026-01-14T12:00:00Z",
      "due_by": "2026-01-14T12:30:00Z",
      "state": "did_not_finish",
      "expected": true,
      "runs": [
        "run-14"
      ]
    }
  ],
  "alarms": [
    {
      "code": "did_not_finish",
      "workflow": "morning-check",
      "scheduled_for": "2026-01-14T12:00:00Z",
      "message": "morning-check: the run for 2026-01-14T12:00:00Z has not finished: run-14 started at 2026-01-14T12:00:03.510Z, stopped in send-report, and has no finish time. It was due to finish by 2026-01-14T12:30:00Z"
    }
  ],
  "paused": [],
  "unread_workflows": [],
  "unmatched_runs": [],
  "unexpected_workflows": [],
  "messages": [
    "morning-check: the run for 2026-01-14T12:00:00Z has not finished: run-14 started at 2026-01-14T12:00:03.510Z, stopped in send-report, and has no finish time. It was due to finish by 2026-01-14T12:30:00Z"
  ]
}
```

The `cases/` folder holds an input for each alarm in "Lesson", for each rule above and for each kind of bad input, with the result that the check must give. Each case says in its `description` what it proves.
