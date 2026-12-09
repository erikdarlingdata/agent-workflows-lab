# change-significance

Decides whether a measured change against a baseline deserves a person's time. It compares medians against two thresholds and needs enough samples on each side. It needs a second window before it calls a regression. When a side mixes two populations, it reports two shapes instead of one verdict.

| Field | Value |
|---|---|
| Kind | Check. |
| Input | One JSON object: `metric` (name and unit), `baseline`, `current` and an optional `confirm` list of measured samples, optional `thresholds` and optional `totals`. See "Input". |
| Output | One JSON object: `status`, `decision`, `continue`, `reasons`, `metric`, `stats` and `thresholds`. See "Output". |
| Status words | `ok` when the check made a decision: `regression`, `watch`, `improvement`, `no_change` or `two_shapes`. `not_collected` when `baseline`, `current` or a given `confirm` holds fewer samples than `min_samples`, with the decision `undecided`. `precondition` when the input is not valid or its values are too far apart to compare, with the decision `undecided` and one reason for each problem. `error` when the check itself failed, with the decision `undecided`. The check never returns `empty` or `unavailable`. This follows CONTRIBUTING rule 3 as amended in #20: the status says whether the check could decide. So every decision that it made is `ok`, including `regression` and `watch`, and `continue` says whether the run goes on. |
| Changes | Nothing. |
| Permissions | None. It reads only its JSON input. The step that reads the samples needs its own permissions. See "Where samples come from". |
| Time limit | None of its own. It does no I/O apart from reading its input, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as `continue` false. |
| Test | `python components/change-significance/test_change_significance.py`. Each file in `test-data/` holds an input and the result that it must get, with the exact list of reasons. The test catches a check that calls a regression when the mean of the current window is 20% above the mean of the baseline: that naive check gets at least 45 of the 56 cases wrong, including 27 with valid input. The test also plants 51 defects, one at a time, and fails if one of them passes every check. |

## Lesson

A morning check that compares a query's or a job's numbers with a baseline raises false regressions in a few ways that repeat. Each false alarm costs a person a morning, and after a few of them people stop reading the alarms.

- **A big percent of a small number.** A query that went from 2 ms to 4 ms is 100% slower, and it is not worth anyone's time. A change must pass a relative threshold and an absolute threshold, and the absolute threshold is in the metric's own unit.
- **Too few samples.** Three executions after a restart, or one run on a cold cache, decide nothing. Each side needs a minimum number of samples.
- **An average hides two populations.** A query that runs with two plans has two groups of times. Its mean moves when the mix of plans moves, and the plans have not changed. The honest report is "two shapes", not "slower". So the check uses medians, and it finds a side with two clear groups and reports it instead of one verdict.
- **One window is not a trend.** A regression in one window must show in a second window before it alarms. Until then it is `watch`, not `regression`.
- **Per call and in total are two measures.** A query can be slower per call and cost less in total, because it ran fewer times. The reverse happens too. When the input gives totals, the check compares them per hour. When the total per hour did not rise, a change that is worse per sample is `watch`, not `regression`. It is never cleared, because calls that time out or stop early lower the total too. The reasons say which measure moved.
- **Compare measured values, never cost estimates.** An optimizer cost is an estimate from the plan, not a measurement. The check takes only samples in a named unit of time or reads.

## Decisions

| Decision | When | Exit code |
|---|---|---|
| `regression` | The current median is worse than the baseline median by both thresholds. The `confirm` median is worse by both thresholds too. If `totals` is given, the total per hour rose. | 1 |
| `watch` | The current median is worse by both thresholds, and no `confirm` window was given. Or only the `confirm` window is worse, and the current window is fine or better. Or the median rose, but the total per hour did not (see "Per call and in total"). This is not an alarm. Check again with a later window. | 1 |
| `improvement` | The current median is better by both thresholds. If a `confirm` window is given, it is better too. An improvement raises no alarm, so it needs no `confirm` window. | 0 |
| `no_change` | The change misses a threshold. Or the current window was worse and the `confirm` window was not, so it was in one window only. Or the current window was better and the `confirm` window was neither better nor worse. | 0 |
| `two_shapes` | A side has two clear groups. The check does not compare medians. A person looks for two plans or two kinds of call. | 1 |
| `undecided` | No decision: too few samples on a side (`not_collected`), bad input (`precondition`) or a crash (`error`). | 1 |

"Worse" means higher. Every unit that the check knows is a time or a count of reads, and for each of them more is worse.

### The exit code

The exit code is `0` only when the decision is `no_change` or `improvement`. Then `continue` is true too. Every other result exits `1`: a decision that needs a look, too little data, bad input, a crash, and input that is not JSON. So an engine that branches on the exit code fails closed: a crash never reads as "no change".

When the exit code is `1`, the workflow reads `decision` to choose what to do:

- `regression`: raise the alarm, with the reasons.
- `watch`: raise no alarm. Run the check again when the next window is over.
- `two_shapes`: ask a person to look at the plans or the kinds of call. This is not a regression.
- `undecided`: report "could not check", with the reasons. Never report it as no change.

If the output cannot be read as JSON, the workflow reports "could not check".

### Why `not_collected` for too few samples

Too few samples needs a word from the list in `CONTRIBUTING.md`.

- `ok` and `empty` are wrong. The check made no decision, and rule 3 of the contributing rules forbids them for a step that did not do its job.
- `precondition` means that the input is not valid. A list of three good samples is valid input. A workflow must tell a broken call from a window that holds too little data. The first needs a fix to the wiring, and the second needs more time. One word for both hides that.
- Arrays or objects nested more than 100 levels deep are refused with `precondition` and one reason, "the input is nested too deeply: at most 100 levels of arrays and objects are read". The limit is the same on every Python version, so a deep nest gets the same result everywhere.
- `not_collected` says that the source did not hold enough measured data for the window. In this lab, `collection-health-gate` already uses it for an expected source that has no run in its window. That is the true statement here.

A thin `confirm` is `not_collected` too, not a window that the check skips. A query that got much slower often runs fewer times, because calls time out or a job stops early. So the newest window is often the thin one, and a decision on the older window alone would read as a clear morning.

An empty list is different: it is a `precondition`. A read step that returns no samples at all failed, or the query did not run in the window. The check cannot tell those apart, so the caller must decide what no rows means before it calls this check.

## Input

| Field | Required | Meaning |
|---|---|---|
| `metric` | Yes | `name`: a name for the measure, such as `cpu_ms_per_execution`. `unit`: one of the units in "Units". |
| `baseline` | Yes | The samples from the window that you compare against, as a list of numbers in the metric's unit. |
| `current` | Yes | The samples from the window that you check. |
| `confirm` | No | The samples from a later window than `current`, with no overlap. Leave it out, or pass `null`, when there is no later window yet. It needs `min_samples` like the other two sides, and an empty list is a `precondition`. |
| `thresholds` | No | Any of the fields in "Thresholds". A field that you leave out takes its default. |
| `totals` | No | `baseline` and `current`: the total of the metric over each window, such as the CPU milliseconds of all calls in a day. `baseline_hours` and `current_hours`: the length of each window in hours, above 0. All four are required when `totals` is given. The check compares the totals per hour, so a week can be compared with a day. |

A sample is one measured value: one execution, one run of a job, or one row of runtime statistics for one plan in one interval. Do not average samples together before you call the check. An average of two plans is a number that no execution had, and it hides the two shapes.

Every sample must be a finite number of at least 0. `true`, `false`, `null`, strings such as `"12 ms"`, `NaN`, infinity and integers too large for a float are refused. `metric.name` must be a string that is not blank, and `metric.unit` a string from "Units". A value of the wrong type is named as the wrong type, not as missing. Any field that the check does not read is a `precondition`, in the input, in `metric`, in `thresholds` or in `totals`. So nobody believes that a field such as `tolerance` applied when it did not. A `precondition` lists every problem, not only the first.

### Units

| Unit | Meaning | Default `min_absolute` |
|---|---|---|
| `us` | Microseconds. | 5000 |
| `ms` | Milliseconds. | 5 |
| `s` | Seconds. | 0.005 |
| `reads` | Logical or physical reads, in 8 KB pages. | 1000 |

The default for the three time units is 5 ms of time. It suits per-execution numbers for a query. For a job that runs for minutes, set `min_absolute` yourself. A unit that holds the word `cost` is refused with its own reason, and any other unit is refused too. To add a unit, add it to `UNITS` in the code with its default.

### Thresholds

| Field | Default | Meaning |
|---|---|---|
| `min_relative` | 0.2 | The smallest change that counts, as a fraction of the baseline median. 0.2 is 20%. It must be above 0. A drop is never more than 100%, so a value above 1 turns off `improvement`. Both `improvement` and `no_change` continue, so this cannot let a regression through. |
| `min_absolute` | See "Units" | The smallest change that counts, in the metric's unit. It must be above 0, because a check with no absolute threshold calls 2 ms to 4 ms a regression. |
| `min_samples` | 10 | The fewest samples that `baseline`, `current` and `confirm` each need. A whole number from 3 to 100000: the median of two samples is their mean, and a larger value is a wrong setting, not a window that is short of data, so it is a `precondition`. A long value in a reason is cut short. |
| `min_shape_share` | 0.2 | The smallest share of a side's samples that one shape must hold. Above 0 and at most 0.5. |

A change passes when it is at least `min_absolute` and at least `min_relative`. A change equal to a threshold passes it. When the baseline median is 0, the change has no percentage, and the absolute threshold decides alone. When the baseline median is so close to 0 that the percentage is too large for a number, the result is a `precondition`.

## Output

| Field | Meaning |
|---|---|
| `status` | One of the status words above. |
| `decision` | One of the decisions above. |
| `continue` | True only when `status` is `ok` and `decision` is `no_change` or `improvement`. It matches the exit code. |
| `reasons` | Always at least one line, in plain words, with the medians, the change, the sample counts and the threshold that decided. For a `precondition`, one line for each problem. |
| `metric` | The metric as read, or `null` when it was not valid. |
| `stats` | For `baseline`, `current` and `confirm`: `samples`, `median` and `shapes`. Then `change_absolute` and `change_relative` of the current median against the baseline median, the same two for `confirm`, and `total_change_relative`, the change of the total per hour. A value that the check did not use is `null`: no medians when a side has too few samples, and no median for a side with two shapes. `stats` is `null` for a `precondition` or an `error`. |
| `thresholds` | The thresholds that the check used, with the defaults filled in. |

For a side with two shapes, `shapes` holds `low` and `high`. Each has its `samples` and its `median`. `low` also has its `top`, the highest sample of the low group, and `high` has its `bottom`, the lowest sample of the high group.

## Two shapes

The test is simple on purpose. The check sorts a side's samples and looks for a hole that splits them into a low group and a high group, where:

- each group holds at least `min_shape_share` of the samples, and at least 2 samples,
- the lowest sample of the high group is at least twice the highest sample of the low group, and
- the hole is at least `min_absolute` wide.

If more than one hole qualifies, the widest one counts. The check runs the test on `baseline`, on `current` and on `confirm`. If any side has two shapes, the decision is `two_shapes`.

So one cold run in twelve is not a shape: it holds less than 20% of the samples, and the median ignores it. With a lower `min_shape_share`, one cold run is still not a shape, because a shape needs 2 samples. Seven runs near 41 ms and five near 190 ms are two shapes.

The test has limits:

- Two plans whose times are less than twice apart read as one shape. Six runs near 100 ms and six near 160 ms are not found, and their median lands between the two plans. The factor of two is `SHAPE_RATIO` in the code. A smaller factor finds more mixes and calls more noise a second shape.
- One sample in the middle of the hole can hide it, because the test looks at the two samples on each side of the hole.
- Two shapes that overlap, with no clear hole between them, read as one. Then the medians are compared as usual.
- It finds at most two shapes. Three groups read as two, or as one.
- A query that always runs with two plans gets `two_shapes` every time. That is true. Look at the plans once, and fix the cause or remove the query from the check.

## Per call and in total

The samples are per call, so the decision is about the per-call measure. `totals` adds the total and the length in hours of each window. The check divides each total by its hours, so windows of different lengths compare like with like.

- The median rose by both thresholds, but the total per hour did not rise: the decision is `watch`, not `regression`. The work may cost no more in total, or calls may have timed out or stopped early, which lowers the total too. The check cannot tell the two apart, so it never clears this case.
- The median rose by both thresholds, and the total per hour rose by any amount: the decision stays. The reasons say that the total rose too.
- The current median did not get worse, and the total per hour rose by `min_relative` or more. Then a `no_change` or an `improvement` stays, and the reasons say that the total rose. If the total cost matters, run this check again with the totals of several windows as the samples.

## Where samples come from

Use samples that measure what ran:

- Query Store keeps one row in `sys.query_store_runtime_stats` for each plan in each interval. `avg_cpu_time` and `avg_duration` are in microseconds, so the unit is `us`. Keep one sample for each plan in each interval. Do not average the plans together. Reading it needs `VIEW DATABASE STATE` in the database.
- `sys.dm_exec_query_stats` keeps totals since the plan went into the cache. Take two snapshots. The change in `total_worker_time` divided by the change in `execution_count` is one sample, in microseconds. The totals start again from 0 when the plan leaves the cache. Reading it needs `VIEW SERVER STATE`.
- An Extended Events session with `sql_statement_completed` or `rpc_completed` gives one sample for each execution. `cpu_time` and `duration` are in microseconds.
- For a job, `run_duration` in `msdb.dbo.sysjobhistory` is a number in the form HHMMSS. Convert it to seconds before you pass it.

Never pass the estimated cost from a plan, such as `StatementSubTreeCost`. It is an estimate, not a measurement.

## Use

A morning check measures the CPU of one query that reads `dbo.Posts` in StackOverflow2013 by `OwnerUserId`. It reads Query Store for the week before as `baseline` and for yesterday as `current`, and it converts the values to milliseconds. The numbers below are test values.

```
python components/change-significance/change_significance.py posts-cpu.json
```

```json
{
  "metric": {"name": "cpu_ms_per_execution", "unit": "ms"},
  "baseline": [41, 39, 40, 42, 38, 40, 41, 43, 39, 40, 42, 40],
  "current": [71, 69, 72, 70, 68, 73, 70, 71, 69, 74, 70, 72]
}
```

The output, with the exit code `1`:

```json
{
  "status": "ok",
  "decision": "watch",
  "continue": false,
  "reasons": [
    "The median of current is 70.5 ms (12 samples) against 40 ms in baseline (12 samples): +30.5 ms, +76.2%.",
    "Only one window shows it, so this is watch, not regression. Pass the next window as confirm."
  ],
  "metric": {"name": "cpu_ms_per_execution", "unit": "ms"},
  "stats": {
    "baseline": {"samples": 12, "median": 40.0, "shapes": null},
    "current": {"samples": 12, "median": 70.5, "shapes": null},
    "confirm": null,
    "change_absolute": 30.5,
    "change_relative": 0.7625,
    "confirm_change_absolute": null,
    "confirm_change_relative": null,
    "total_change_relative": null
  },
  "thresholds": {"min_relative": 0.2, "min_absolute": 5, "min_samples": 10, "min_shape_share": 0.2}
}
```

The input is read from the file named as the first argument, or from standard input when no file is named. It is read as bytes in UTF-8, or in UTF-16 when it starts with a byte order mark. So the host's text encoding does not matter. The output is ASCII on every host. Any other character in a metric name is written as a `\u` escape, so no code page can change it.

A daily check needs no memory between runs to use `confirm`. Pass the day before yesterday as `current` and yesterday as `confirm`, both against the week before. A change that started yesterday is `watch` on its first morning. A change that lasts two days alarms on the morning after its second day. A change that lasts one day never alarms.

To add totals to this daily check, pass the total for the week before as `totals.baseline` with `baseline_hours` 168. Pass the total for the day before yesterday as `totals.current` with `current_hours` 24. The totals cover the `baseline` and `current` windows only, not `confirm`.

## What the check does not catch

- A slow change that creeps up by less than the thresholds each day. Compare against an older baseline to see it.
- A change in the baseline itself. If the baseline window held a bad day, the check compares against that bad day.
- A wrong unit. If the caller passes microseconds as `ms`, the absolute threshold is 1,000 times too small. The check trusts the unit.
- Samples from the wrong query or the wrong plan. The check compares the numbers that it gets.
- The same window passed twice. If `confirm` holds the same samples as `current`, the check reads it as a second window and can call a `regression`. The check sees no times, so it cannot tell.
