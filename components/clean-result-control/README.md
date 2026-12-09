# clean-result-control

Decides whether a "nothing found" result counts as clean, from a control that proves the source covered the whole window.

| Field | Value |
|---|---|
| Kind | Check. |
| Input | One JSON object with `result` (the reader's output) and `control` (what the reader learned about its source). See "Input". |
| Output | One JSON object: `status`, `continue`, `can_report_clean`, `complete`, `reasons`, `source`, `window`. See "Output". |
| Status words | The status says whether the check could judge the read, as rule 3 of `CONTRIBUTING.md` asks. `ok` or `empty` when it judged the read, `precondition` when it cannot read its input, and the read's own word when the read did not cover the window. What the check found goes in `continue` and `reasons`. See "Status". |
| Changes | Nothing. |
| Permissions | None. It reads only its JSON input. The reader that fills `control` needs its own permissions, listed under "Control fields". |
| Time limit | None needed. It does no I/O apart from reading its input. |
| Test | `python components/clean-result-control/test_clean_result_control.py`. It catches a check that trusts the reader's `empty`. Each of the 42 files in `test-data/` holds an input and the verdict it must get: `status`, `continue`, `can_report_clean`, `complete` and `reasons`. Every case runs through `check()`, on the command line with its exit code, and under a stand-in for the time parsing of Python 3.10. One test runs a trusting check over the same files and asserts that it fails them. Other checks read UTF-8 from a cp1252 pipe and a UTF-16 file, and refuse `NaN`. Then the test plants 31 known defects one at a time, such as "a refused verdict continues", "an ok with items and a coverage gap continues" and "exit 0 whatever continue says". It fails if a planted defect passes every check, or if the folder holds fewer cases than it should. |

## Lesson

A reader that finds nothing returns the same answer whether the night was quiet or the reader was blind. A workflow that reports that answer as "clean" turns every failure to look into a clean morning. These are the ways a reader goes blind without an error:

- The source kept less history than the window. The oldest event it still holds is newer than the start of the window, so the first hours of the night have no record. "No deadlocks" meant "no record of that time".
- The login could not see the source. SQL Server hides objects and rows that a login has no permission to see, and it does not raise an error for that. A query returns no rows. An existence test treats an existing object as missing, so a `DROP ... IF EXISTS` does nothing and the step still reports success.
- The reader looked in the wrong place. Extended Events sessions and msdb job history belong to one instance. A reader can connect to another node of an availability group, or to a restored copy. Then it sees that instance's night, not the one you asked about.
- Collection stopped during the night. If it did not come back, the source holds old history and nothing recent. If it came back before the morning, only a stretch in the middle of the night has no record. The ends of the window look healthy in that case, so the control also gives the longest stretch in the window with no record.
- The control looked at a different window than the result. A rollup or a sample that covered only part of the night made a healthy source look dead. The same gap could make a dead source look healthy. And a control that counts a week lets a week of records stand in for one night. So the check refuses a control whose window does not start and end at the same times as the result's window.

The fix is the same each time: before an empty result counts, prove that the source could have shown something. The proof is a positive control, and the reader collects it from the same source, for the same window, under the same login.

## Input

```json
{
  "result": {
    "status": "empty",
    "items": [],
    "source": "system_health deadlocks",
    "window": {"start": "2026-01-14T00:00:00Z", "end": "2026-01-14T07:00:00Z"}
  },
  "control": {
    "source": "system_health deadlocks",
    "instance": "example-instance",
    "window": {"start": "2026-01-14T00:00:00Z", "end": "2026-01-14T07:00:00Z"},
    "reachable": true,
    "can_read": true,
    "collecting": true,
    "oldest_kept": "2026-01-10T03:12:00Z",
    "newest_kept": "2026-01-14T06:58:00Z",
    "activity_in_window": 84,
    "longest_quiet_minutes": 12,
    "error": null
  },
  "expected_instance": "example-instance",
  "max_lag_minutes": 60
}
```

The input is read from the file named as the first argument, or from standard input when no file is named. It is read as bytes in UTF-8, or in UTF-16 when it starts with a byte order mark. So the host's text encoding does not matter. `NaN` and `Infinity` are not JSON, so input that holds them is a `precondition`. Times are ISO 8601 with a time zone, such as `2026-01-14T06:58:00Z`. They may have any number of fraction digits, and the check keeps six.

`result.items` is a list. It is empty when the status is `empty`, and not empty when the status is `ok`. `expected_instance` comes from the workflow's own settings, not from the reader. It is optional, and without it the check cannot catch a reader that connected to the wrong instance. `max_lag_minutes` is optional, and the default is 60. It is the longest time that the source may go with no record, between two records or at either end of the window. It must be shorter than the window, because a limit as long as the window cannot fail.

### Control fields

The reader fills these fields. It reads them from the same source, for the same window, with the same login as the result.

| Field | Meaning | Where a reader can get it |
|---|---|---|
| `source` | The same name as `result.source`. | The reader. |
| `instance` | The instance that the reader's connection reached. | `SELECT @@SERVERNAME` on the same connection. Through an availability group listener, it names the node, not the listener. |
| `window` | The window that the control looked at. It must start and end at the same times as the result's window. | The reader. |
| `reachable` | The reader connected to the source. | The connection itself. |
| `can_read` | The login has the permission the read needs. | `HAS_PERMS_BY_NAME(NULL, NULL, N'VIEW SERVER STATE')` for the system_health session and the DMVs. For msdb job history, `HAS_PERMS_BY_NAME(N'msdb.dbo.sysjobhistory', N'OBJECT', N'SELECT')`. |
| `collecting` | The source is on and records. This is the state at the time of the read, so it cannot show a stop that ended before the read. `longest_quiet_minutes` shows that. | For an Extended Events session, a row for it in `sys.dm_xe_sessions`. For Query Store, `actual_state_desc` in `sys.database_query_store_options`. For SQL Agent history, the agent service status in `sys.dm_server_services`. |
| `oldest_kept` | The oldest record that the source still holds, or null if it holds none. | The smallest event time in the session's file target, the oldest row of job history, or the oldest Query Store interval. |
| `newest_kept` | The newest record that the source holds, or null. | The largest of the same times. |
| `activity_in_window` | How many records of any kind the source made in the window, before the reader's filter. | Count every event in the window, not only the deadlocks. Pick a kind of record that the source makes on a quiet night too, and test on your own instance that it does. |
| `longest_quiet_minutes` | The longest stretch in the window with no record of any kind, in minutes. Count the stretch from the start of the window to the first record and from the last record to the end of the window too. | Sort the times of the same records that `activity_in_window` counts, and take the largest step between them, for example with `LAG`. If the source has a run log that `collection-health-gate` reads, the gate tests the same gap, and this field can come from the same run log. |
| `error` | Text of an error the control hit, or null. | The reader. |

## Output

```json
{
  "status": "empty",
  "continue": true,
  "can_report_clean": true,
  "complete": true,
  "reasons": [],
  "source": "system_health deadlocks",
  "window": {"start": "2026-01-14T00:00:00Z", "end": "2026-01-14T07:00:00Z"}
}
```

`continue` is true only when the status is `ok` or `empty` and `reasons` is empty. `can_report_clean` tells those two verdicts apart: it is true only for a confirmed `empty`. `complete` is true only when the control proved that the read covered the whole window. `reasons` says in plain words why the run stops, so the report can say why it could not check.

## Status

The status word says whether the check could judge the read. `continue` says whether the run goes on.

| What the check found | `status` | `continue` | `can_report_clean` | `complete` |
|---|---|---|---|---|
| The reader found items, and the control proves that the read covered the window. | `ok` | true | false | true |
| The reader found nothing, and the control proves that the read covered the window. | `empty` | true | true | true |
| The check read its input and refused it. | `ok` | false | false | false |
| The control shows a gap in coverage. | the word of the gap | false | false | false |
| The reader returned `unavailable`, `not_collected`, `precondition` or `error`. | the reader's word, with its reasons | false | false | false |
| The check cannot read its input. | `precondition` | false | false | false |
| The check itself failed. | `error` | false | false | false |

A refusal is a job done. The check read its input and found that it cannot vouch for it, as `number-check` does with a number that is not in the data. So the status is `ok`, `continue` is false, and `reasons` says why. The check refuses these:

- A result whose status word and items disagree: `empty` with items, `ok` with no items, or no list of items.
- A result with no control, or a control with an `error`.
- A control for a different source, instance or window than the result.
- A control field that is missing or that the check cannot use. `reachable`, `can_read` and `collecting` must be `true` or `false`. Only `false` gives the gap's word below. A missing flag points to the wiring that built the control, not to the source. The other fields are `window`, `oldest_kept` and `newest_kept`, which must be times, and `activity_in_window` and `longest_quiet_minutes`, which must be numbers. `NaN` is not a number that the check can use. A null `oldest_kept` or `newest_kept` is not missing: it says that the source holds no history.

A gap in coverage keeps the word of the read:

- `unavailable` when the reader could not reach the source.
- `precondition` when the reader's login could not read the source.
- `not_collected` when the source did not record the whole window:
  - The source was not recording, or it holds no history.
  - Its history starts after the window starts.
  - It stopped recording before the window ends.
  - It recorded nothing in the window.
  - It went longer than `max_lag_minutes` with no record.

This is true when the reader found items too. The items can be correct, but the read did not cover the window, so the run stops. When more than one applies, an unreachable source comes first, then a login that cannot read the source. After those, a field that the check cannot use comes before the other gaps. A source with no history at all is the one exception, and it is `not_collected`.

The check cannot read its input, and returns `precondition`, in these cases:

- The input is not JSON, holds `NaN` or `Infinity`, or is not an object.
- The input has no `result`, or the result's status word is not one that the contract knows.
- `result.window` is missing, or it is not two times with the end after the start.
- `max_lag_minutes` is not a number of minutes, or it is not shorter than the window.

`error` comes only from a crash in the check itself, or from a reader that returned `error`.

## Use

The engine runs the reader, then passes the reader's result and control to this check:

```
python components/clean-result-control/clean_result_control.py night.json
```

The exit code is 0 when `continue` is true, and 1 for every other verdict, as in `number-check` and `approval-gate`. So an engine that reads only the exit code stops on every stop. With exit 1, the check still prints the verdict and its reasons.

The workflow goes on only when `continue` is true. Then it reports "clean" when `can_report_clean` is true, and it reports the items when `can_report_clean` is false. When `continue` is false, it reports "could not check" with the reasons.
