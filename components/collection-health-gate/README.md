# collection-health-gate

Stops the workflow with "could not check" unless every expected collector ran, and succeeded, all through the window that the later steps read.

| Field | Value |
|---|---|
| Kind | Gate. |
| Input | One JSON document on standard input, or the path of a JSON file as the only argument. It holds the window, the time the run log was read, the expected sources with a gap limit for each, the collection runs, and any errors from reading the run log. "Input" below lists the fields. |
| Output | One JSON document on standard output: the overall status, `continue`, `result`, one entry for each expected source, and one message for each problem. The exit code is `0` when `continue` is `true` and `1` otherwise. |
| Status words | `ok`: every expected source has a successful run within its gap limit of the window start, of the window end, and of its other runs. `not_collected`: an expected source has a longer gap or no successful run in the window. `unavailable`: the run log of an expected source could not be read. `precondition`: the input is not valid, so nothing was checked. `error`: the gate itself failed. The gate never returns `empty`, because it reports no findings. |
| Changes | Nothing. |
| Permissions | None. It reads its input and writes standard output. It opens the input file when you name one, and no database or network connection. |
| Time limit | None of its own. It does no database or network I/O, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/collection-health-gate/test_gate.py`. It runs the twenty-four cases in `cases/` and the command line rules. Then it plants thirty-two known defects one at a time, such as "a source that ran once in the window passes", "a backfilled run counts at its sample_time" and "a gate that cannot answer lets the work continue". It fails if any case gives the wrong result, if the folder holds fewer cases than it should, or if a planted defect passes every check. |

## Lesson

A collector that stops writes nothing, and nothing looks the same as a quiet night. A deadlock query over a night with no collection returns zero rows, which is a valid and empty answer, and the morning report says "clean". These failures came from the field:

- The collector stopped in the night, and the report said there was nothing to report.
- The collector restarted and backfilled samples, stamped with the times it had missed. The gap looked covered, and rate math across it was wrong.
- The collector skipped writing a sample when nothing had changed, so a quiet stretch and a dead stretch looked the same.
- A health check failed to run, and its failure let the work continue. A check that cannot answer is its own result, and it stops the work.

So the gate looks at the runs of the collector, not at what the runs found. It judges each run by the time it ran, not by the time its data describes. It counts only successful runs. Every result other than `ok` stops the work, and so does a crash of the gate.

## Input

| Field | Required | Meaning |
|---|---|---|
| `window_start`, `window_end` | Yes | The window that the later steps read, as ISO 8601 times with a UTC offset, such as `2026-01-15T00:00:00Z`. |
| `as_of` | Yes | The time the run log was read. A window that ends after `as_of` is not over, so the gate returns `precondition`. |
| `expected` | Yes | One entry for each source that must be collected: `source` (the name) and `max_gap_seconds` (the longest time allowed with no successful run). It comes from the workflow's settings, never from the run log, so a source that is missing from the log is still checked. A source passes only with a successful run inside the window, so list only sources that run in every window, such as sources that run more often than the window is long. A daily collector under a one-hour window would stop the gate on most mornings, and people would learn to ignore the stop. Leave such sources out of this gate. |
| `runs` | Yes | One entry for each time a collector ran, from the run log: `source`, `ran_at` (when it ran, by the clock at that time) and `succeeded` (`true` or `false`). `sample_time` is optional: the time that the collected data describes. Only the runs whose `ran_at` is from `window_start` to `window_end`, both included, count. The gate ignores a run outside the window. |
| `read_errors` | No | One entry for each failure to read the run log: `message`, and `source` if the failure was for one source only. An entry with no `source` makes every source `unavailable`. An entry for a source that is not expected goes into `messages` and changes no status. |

Times need a UTC offset. A time with no offset reads as UTC on one computer and local time on another, which hides a gap or makes one, so the gate returns `precondition` for it.

Arrays or objects nested more than 100 levels deep are refused with `precondition` and one message, "the input is nested too deeply: at most 100 levels of arrays and objects are read". The limit is the same on every Python version, so a deep nest gets the same result everywhere.

The collector must write one run entry each time it runs, including the runs that wrote no rows. If it writes an entry only when it found something, a quiet night shows up as a gap, and the gate stops with `not_collected`. That stop is the right result: fix the run log, not the gate.

## Output

| Field | Meaning |
|---|---|
| `status` | The worst status of the input check and of the sources, in this order: `precondition`, `error`, `unavailable`, `not_collected`, `ok`. |
| `continue` | `true` only when `status` is `ok`. |
| `result` | `collection healthy` when `continue` is `true`, else `could not check`. |
| `sources` | For each expected source: `status`, `max_gap_seconds`, `runs_in_window`, `failed_runs`, `backfilled_runs` (runs whose `sample_time` is more than `max_gap_seconds` before `ran_at`), `longest_gap_seconds`, and `gaps`, with the `start`, `end`, `seconds` and `failed_runs` of each gap that is longer than the limit. |
| `unexpected_sources` | Sources that have runs but are not expected. A name here often means the expected name is spelled differently from the name in the run log. |
| `messages` | One line for each problem, with the measured values. |

## What the gate does not catch

- A collector that runs, records success and reads the wrong thing, such as a filter that matches no database. The `clean-result-control` idea covers that: a "nothing found" result needs a control that proves the source had data.
- A collector that covers some databases or some servers and not others. Give each one its own source name if the later steps need all of them.
- A wrong clock on the collector. The gate trusts `ran_at`.

## Use

The workflow runs the gate after it reads the run log and before any step that reads the collected data. The engine continues only on exit code `0`, and a step that reads the JSON continues only when `continue` is `true`.

```
python components/collection-health-gate/gate.py night.json
```

In this `night.json`, the deadlock collector ran twice, failed once at 00:35 and then stopped:

```json
{
  "window_start": "2026-01-15T00:00:00Z",
  "window_end": "2026-01-15T01:00:00Z",
  "as_of": "2026-01-15T01:00:30Z",
  "expected": [
    {"source": "deadlocks", "max_gap_seconds": 1200}
  ],
  "runs": [
    {"source": "deadlocks", "ran_at": "2026-01-15T00:05:00Z", "succeeded": true},
    {"source": "deadlocks", "ran_at": "2026-01-15T00:20:00Z", "succeeded": true},
    {"source": "deadlocks", "ran_at": "2026-01-15T00:35:00Z", "succeeded": false}
  ]
}
```

The gate exits with `1` and writes:

```json
{
  "status": "not_collected",
  "continue": false,
  "result": "could not check",
  "window_start": "2026-01-15T00:00:00Z",
  "window_end": "2026-01-15T01:00:00Z",
  "as_of": "2026-01-15T01:00:30Z",
  "sources": [
    {
      "source": "deadlocks",
      "status": "not_collected",
      "max_gap_seconds": 1200,
      "runs_in_window": 3,
      "failed_runs": 1,
      "backfilled_runs": 0,
      "longest_gap_seconds": 2400,
      "gaps": [
        {
          "start": "2026-01-15T00:20:00Z",
          "end": "2026-01-15T01:00:00Z",
          "seconds": 2400,
          "failed_runs": 1
        }
      ]
    }
  ],
  "unexpected_sources": [],
  "messages": [
    "deadlocks: no successful run from 2026-01-15T00:20:00Z to 2026-01-15T01:00:00Z (2400 s, the limit is 1200 s), 1 failed run(s) in that time"
  ]
}
```

The `cases/` folder holds an input for each failure in "Lesson" and for each kind of bad input, with the result that the gate must give. Each case says in its `description` what it proves.
