# change-candidates

Turns the answers of the three change reads of one server into the sets of changes to review, with a key, a state and three windows for each set, and stops the run when it cannot say that no change happened.

| Field | Value |
|---|---|
| Kind | Fixed step, with a stop. It judges the answers of other steps, so it reports their words. |
| Input | One JSON document on standard input, or the path of a JSON file as the only argument. It holds `server`, `as_of`, `window_hours`, the result of the `server_config` gate, and the answers of `get_server_config_changes`, `get_database_config_changes` and `get_trace_flag_changes`. "Input" below lists the fields. |
| Output | One JSON document on standard output: `status`, `continue`, `outcome`, `sets`, `skipped`, `counts` and `reasons`. The exit code is `0` when `continue` is `true` and `1` otherwise. |
| Status words | `ok`: at least one set. `empty`: no set to review. `unavailable`: a change read said it could not answer, or it did not cover the run window, or the gate said so. `not_collected`: a read, or the gate, said that. `precondition`: the input is not valid, a read was refused (`invalid`), or the gate result contradicts itself, so nothing was checked. `error`: the step itself failed, or a read or the gate said `error`. A stop takes the worst word found, in the order `precondition`, `error`, `unavailable`, `not_collected`. |
| Changes | Nothing. |
| Permissions | None. It reads its input and writes standard output. It opens the input file when you name one, and no database or network connection. |
| Time limit | None of its own. It does no database or network I/O, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/change-candidates/test_change_candidates.py`. It runs the 70 cases in `cases/`, the keys that the cases name against each other, the depth limit and the command line rules. Then it plants 86 known defects one at a time, such as "a trace flag set is placed", "a gap of 2 hours cannot be placed", "the rows are not sorted for the key" and "an answer that says window_truncated is believed". It fails if any case gives the wrong result, if the checks find a problem in the unchanged step, or if a planted defect passes every check. |

## Lesson

A change is judged by comparing the hours before it with the hours after it. That comparison goes wrong in four ways, and each one reads as "the change did nothing":

- The hours after the change are not over yet. A change judged on 3 hours of data has no later window to confirm a worse result, so a rise can only be a `watch`. The step holds such a set as `too_recent` until its confirm window has passed and the collectors have written it.
- The change cannot be placed. The reads say a change happened between two captures. When the capture before it is missing, or is more than 2 hours earlier, the change could have happened at any time in that gap, and the windows around it mean nothing. Trace flag rows carry no previous capture, so their sets are never placed.
- The read looked at too little. A store that begins after the window start, or an answer that says `window_truncated`, has not seen the changes of the missing hours. An empty answer from it is not "no change". The step stops with `unavailable` and never reports `no_change`.
- The same change is reviewed twice, or two different changes share a review. The key of a set is the SHA-256 of its server, source, change time and rows, so the same change always has the same key, whatever order the read returned its rows in, and a changed row is another change.

## Input

| Field | Required | Meaning |
|---|---|---|
| `server` | Yes | The server of the run, as the reads name it. Every data answer must name the same server. |
| `as_of` | Yes | The end of the run window, as an ISO 8601 time with a UTC offset. A time with no offset reads as UTC on one computer and as local time on another, so the step returns `precondition` for it. |
| `window_hours` | Yes | The length of the run window, a whole number of at least 24 (a set is ready from `as_of` minus 24 hours, so a shorter read starts after the oldest ready change and would answer `no_change` for every change there; the step refuses it with `precondition`). The window starts at `as_of` minus `window_hours`. Every read of the run used the same `as_of` and `hours_back`. |
| `gate` | Yes | The result of the `server_config` gate (`collection-health-gate`): `status` (a status word) and `continue`. `continue` must be `true` exactly when `status` is `ok`, or the step returns `precondition`. Only these two fields are read. |
| `answers` | Yes | One answer for each of `server_config`, `database_config` and `trace_flags`, the answers of the three reads, as the reads wrote them. An answer that is not there is a `precondition`: a read that was not made is not an empty read. |

An answer is one of these, and the fields named in the table are the ones the step reads. The path and line are in the Lite code of the PerformanceMonitor repository (`dev`), for the three change reads in `Lite/Mcp/McpConfigHistoryTools.cs`.

| Answer | Fields read | Where Lite writes them |
|---|---|---|
| A data answer (no `status`, or `ok`) | `server`, `changes`, `window_truncated`, `effective_start` | server_config `:75`, `:83`, `:79`, `:80`. database_config `:147`, `:156`, `:151`, `:152`. trace_flags `:226`, `:234`, `:230`, `:231`. |
| An empty answer (`status` `empty`) | `hints.window_truncated`, `hints.effective_start` | An empty answer carries the three window keys under `hints` (`:69`, `:141`, `:220`: `AsHints()` at `Lite/Mcp/McpQueryTools.cs:2315`). It carries no `server`, and no rows. |
| Any other `status` | `status` | `unavailable`, `precondition` and `error` stop the run with that word, and so does `not_collected` from `server_config`. A `not_collected` answer from `database_config` or `trace_flags` (the collector does not run on that engine) drops that source: its rows read as none, `reasons` gets one line for it, and the run goes on with the other reads. `invalid`, a refusal of the parameters of the read, stops it with `precondition`. The words are the ones of `McpHelpers.Status` (`PerformanceMonitor.Common/Mcp/McpHelpers.cs:1324`). |

`window_truncated` is required, and must be `true` or `false`, in a data answer and in the `hints` of an empty answer. An answer that does not say whether it covers the window is not read as one that does. `effective_start` is a time or `null` (a store that holds nothing has no start). Lite writes `effective_start` with a `Z` (`PerformanceMonitor.Common/Mcp/McpHelpers.cs:736`).

The rows of a data answer, by source:

| Source | Row fields read | Lite lines (`McpConfigHistoryTools.cs`) |
|---|---|---|
| `server_config` | `change_time`, `configuration_name`, `old_value_in_use`, `new_value_in_use`, `previous_capture_time` | `:85`, `:86`, `:89`, `:90`, `:95` |
| `database_config` | `change_time`, `database_name`, `setting_name`, `previous_capture_time` | `:158`, `:159`, `:160`, `:163`. The `status_changes` list (`:167`) holds the live state of the log, not settings, and is not read. |
| `trace_flags` | `change_time`, `trace_flag` | `:236`, `:237`. The row has no `previous_capture_time` (`:234` to `:243`), so a trace flag set is never placed. |

Every other field of a row stays in the row, and so in the key. `change_time` is the first capture that held the new value, and the change happened between `previous_capture_time` and it (`:94`).

The row times have no offset. Lite writes them as UTC, with up to 7 digits of fraction (`Lite/Services/LocalDataService.ConfigChanges.cs:65`, `:86`: "naive-UTC", written by `ToString("o")` at `McpConfigHistoryTools.cs:85`), so a row time with no offset reads as UTC and the fraction is cut to 6 digits. The one exception is `effective_start`, a floor: it is compared with the window start at the full precision of its text, so a store that starts 100 ns after the window start is not read as reaching it, even when `as_of` has a 7th digit, and one that starts at it, or before it, is. An `as_of` whose window starts before year 1 is a `precondition`. A row time that is not an ISO 8601 time, or hour 24, or a `previous_capture_time` after its `change_time`, is a `precondition`. The step lists one problem for each bad value (at most 50 lines), and judges no row.

## The states

A set is the rows of one source with one `change_time` (the same instant, however it is written). T is its `change_time`. A set gets the first state that fits, in this order:

| State | When | What the run does with it |
|---|---|---|
| `too_recent` | T plus 12 hours 15 minutes is after `as_of`. | It waits. A later run takes it. |
| `too_old` | T is before `as_of` minus 24 hours. | It goes on, and the flow notes that it could not check. |
| `cannot_place` | The set has no `previous_capture_time`, or T minus it is over 2 hours (exactly 2 hours is placed), or the source is `trace_flags`, or another change of the same server has a change time from T minus 24 hours to T plus 12 hours (both ends included). The `reason` names the other change (up to 3, with the source and the time of each). | The same. |
| `ready` | None of the above: T is from `as_of` minus 24 hours to `as_of` minus 12 hours 15 minutes. | It is reviewed. |

A set that is otherwise `ready` is also `cannot_place` when another set of the run has a different change time inside its span, from the start of its baseline to the end of its confirm window. The windows of a set know only its own T, so the after-window of the first change holds the second one, and the baseline of the second holds the first. Neither could be judged on its own, and `change-verdict` answers `could not check` with the reason of this step, which names the other change. Two sets at the very same instant, such as a server and a database change made together, count as one change event and do not mark each other. Only changes the run read count: a set that is `too_recent` still marks a set it falls inside the span of, and a row skipped as unchanged marks nothing. A change older than the run window is not read, so its effect on a set near the start of the window is not seen.

The time of a set decides before its placement: a trace flag set from 6 hours ago is `too_recent` and waits, and one from 40 hours ago is `too_old`. The design lists `ready` as T from `as_of` minus 24 hours to `as_of` minus 12 hours, and `too_recent` as T plus 12 hours 15 minutes after `as_of`. The two overlap for T from 12 hours 15 minutes to 12 hours before `as_of`, and the step gives that range to `too_recent`, because a set never passes before its settle time.

A server row whose `old_value_in_use` equals its `new_value_in_use`, both known numbers, is skipped: only its configured value changed, and a value that is not in use has not changed anything. A `null` on either side is not a known value, so a row with `null` before and after is a change and joins its set. A skipped row is listed in `skipped` (`source`, `change_time`, `configuration_name`, `value_in_use`, `reason`) and joins no set, so it is not part of the key of the set it shares a time with.

The windows of a set, as ISO 8601 UTC times with a `Z`:

| Window | Span | Why |
|---|---|---|
| `baseline` | T minus 24 hours to T minus 12 hours | The same clock hours a day earlier, so the time of day is not read as a change. |
| `current` | T to T plus 6 hours | |
| `confirm` | T plus 6 hours to T plus 12 hours | A later window that must agree before a regression is believed. |

## The key

`change_key` is the SHA-256, in 64 lower-case hex digits, of the UTF-8 bytes of the canonical JSON of an object with four keys: `server`, `source`, `change_time` (the UTC time of the set with a `Z`, and a fraction only when there is one) and `rows`. The rows are the rows of the set exactly as the read gave them, sorted by their own canonical JSON. The canonical JSON has sorted keys, no spaces and no escaping of non-ASCII text (`ensure_ascii` false). The same rows in another order give the same key. One changed row, another server or another change time gives another key. The numbers and the text of a row are kept as parsed, with no normal form: `160` and `160.0` are two keys, as are `1e16` and `10000000000000000`, and so are two Unicode spellings of one name (NFC and NFD). One Lite writes one form, so a rerun of the same data gives the same key. Another implementation of the key must write the same bytes from the same parsed values.

## Output

| Field | Meaning |
|---|---|
| `status` | See the table of status words. |
| `continue` | `true` when at least one set is not `too_recent`. A run with no set, with only `too_recent` sets or with a stop is `false`. |
| `outcome` | `candidates`: at least one set is not `too_recent`. `no_change`: no set (`status` `empty`). `too_recent`: every set is `too_recent` (`status` `ok`, `continue` false). `changes_not_watched`: a stop. |
| `server`, `as_of`, `window_start`, `window_end` | The run. A stop that happens before the input is read has `server` only when it is valid. |
| `sets` | The sets, ordered by the instant of `change_time` (not its text) and then by source. For each: `change_key`, `source`, `change_time`, `state`, `reason` (null for `ready`), `rows` (sorted) and `windows`. |
| `skipped` | The skipped server rows. |
| `counts` | The number of sets in each state. |
| `reasons` | One line for each set that is not `ready`, each failure of the gate or a read, each dropped source, each problem with the input, and one line when no set is left. |

| Case | `status` | `continue` | `outcome` |
|---|---|---|---|
| The gate or a read failed, or a read did not cover the run window, or the input is not valid | The worst word | `false` | `changes_not_watched` |
| No set (no row, or only skipped rows) | `empty` | `false` | `no_change` |
| Every set is `too_recent` | `ok` | `false` | `too_recent` |
| At least one set that is not `too_recent` | `ok` | `true` | `candidates` |

The only way to `no_change` is a run window of at least 24 hours and answers that say they cover the whole window and hold no row that took effect, from all three reads or, when `database_config` or `trace_flags` said `not_collected`, from the reads that were read (the reason line names them).

## What the step does not catch

- A read that covers the window and still misses a change, such as a collector that ran and stored nothing. The gate looks at the collector.
- An answer whose `hours_back` is not `window_hours`. The step reads the window floor (`effective_start`, `window_truncated`), not the parameters the read was called with.
- Rows of one set that disagree about their previous capture. Every row must pass the placement test, and the first row that fails makes the set `cannot_place`.

## Use

The workflow runs the step after the three change reads and the gate of the `server_config` collector, and before anything that reviews a set. The engine continues only on exit code `0`.

```
python components/change-candidates/change_candidates.py run.json
```

Here the `cost threshold for parallelism` of `lab-f` changed 16 hours before `as_of`, and the other two reads were empty:

```json
{
  "server": "lab-f",
  "as_of": "2026-03-10T12:00:00Z",
  "window_hours": 48,
  "gate": {"status": "ok", "continue": true},
  "answers": {
    "server_config": {
      "server": "lab-f", "hours_back": 48, "effective_start": "2026-03-08T12:00:00.0000000Z", "window_truncated": false, "truncation_note": null,
      "changes": [
        {"change_time": "2026-03-09T20:00:00.0000000", "configuration_name": "cost threshold for parallelism", "new_value_in_use": 5, "old_value_in_use": 50, "previous_capture_time": "2026-03-09T19:00:00.0000000"}
      ]
    },
    "database_config": {"status": "empty", "message": "No database configuration changes detected in the last 48 hours.", "hints": {"effective_start": "2026-03-08T12:00:00.0000000Z", "window_truncated": false, "truncation_note": null}},
    "trace_flags": {"status": "empty", "message": "No trace flag changes detected in the last 48 hours.", "hints": {"effective_start": "2026-03-08T12:00:00.0000000Z", "window_truncated": false, "truncation_note": null}}
  }
}
```

The step exits with `0` and writes (the rows and the key are shortened here):

```json
{
  "status": "ok",
  "continue": true,
  "outcome": "candidates",
  "server": "lab-f",
  "as_of": "2026-03-10T12:00:00Z",
  "window_start": "2026-03-08T12:00:00Z",
  "window_end": "2026-03-10T12:00:00Z",
  "sets": [
    {
      "change_key": "<64 hex digits>",
      "source": "server_config",
      "change_time": "2026-03-09T20:00:00Z",
      "state": "ready",
      "reason": null,
      "rows": ["..."],
      "windows": {
        "baseline": {"start": "2026-03-08T20:00:00Z", "end": "2026-03-09T08:00:00Z"},
        "current": {"start": "2026-03-09T20:00:00Z", "end": "2026-03-10T02:00:00Z"},
        "confirm": {"start": "2026-03-10T02:00:00Z", "end": "2026-03-10T08:00:00Z"}
      }
    }
  ],
  "skipped": [],
  "counts": {"ready": 1, "too_recent": 0, "too_old": 0, "cannot_place": 0},
  "reasons": []
}
```

The `cases/` folder holds an input for each state, each stop, each kind of bad input and each rule of the key, with the result that the step must give. Each case says in its `description` what it proves.
