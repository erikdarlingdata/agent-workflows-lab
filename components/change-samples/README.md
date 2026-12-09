# change-samples

Turns the reads of one change set into the input of `change-significance`, one metric at a time. It cuts each trend into the baseline, current and confirm windows, keeps only the points whose whole span is inside a window, and attaches the thresholds from `config.json`. For Query Store it reads the length of a point from the answer and works out `min_samples` from it. It judges nothing.

| Field | Value |
|---|---|
| Kind | Fixed step. It reads only its JSON input and makes no call to Lite or to the ledger. |
| Input | One JSON object: `windows` (`baseline`, `current` and `confirm`, each with `start` and `end`), `answers` (the answers of `get_wait_stats`, `get_wait_trend` for each wait type, and `get_query_store_duration_trend`) and an optional `config`. See "Input". |
| Output | One JSON object: `status`, `continue`, `windows`, `metrics`, `outcomes` and `reasons`. See "Output". |
| Status words | `ok` when every metric has samples in all three windows and goes to the check. Otherwise the worst word of the metrics, worst first: `precondition`, `unavailable`, `not_collected`. A metric whose read answered `error`, `invalid`, `refused` or a word this step does not know keeps `error` in its own entry in `outcomes` (the word of the read is in `lite_status`), and counts as `unavailable` for the status of the step, because the step runner stops a run whose step status is `error` (`engines/step-runner/step_runner.py`, `top_level`) and the other metrics must still be judged. `precondition` also when the input as a whole is not valid (a window, `answers` or `config` that cannot be read). `error` only when the step itself cannot run: an exception. The step never returns `empty`: a read with nothing in it is `not_collected` here. This follows CONTRIBUTING rule 3 and the way `engines/morning-check/lite_to_gate.py` gives the worst word of its reads (docstring, lines 14 to 18, and the comment at line 189). |
| `continue` | True for every input that could be read, whatever the status. The metrics that were not collected are listed in `outcomes`, and the next step must not read them as clear. False for a `precondition` of the whole input and for `error` of the step itself (a crash). A metric whose read failed never makes it false. |
| Changes | Nothing. |
| Permissions | None. The host step that reads the answers needs its own. |
| Time limit | None of its own. It does no I/O apart from reading its input and `config.json`, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as `continue` false. |
| Test | `python components/change-samples/test_change_samples.py`. Each file in `cases/` holds an input and the result it must get. The test pipes the metrics of the clean case to the real `change_significance.py`. It plants 84 defects, one at a time, and fails when the case that names a defect does not catch it. |

## Lesson

A change review compares the hours after a change with the hours before it. The samples come from three reads that all look alike and are not.

- **A point is a span, not an instant.** A wait trend bucket starts at `time` and runs `bucket_minutes`. A Query Store interval starts at `time` and runs as long as the store's interval is, which the answer shows in the gaps between its points. A point that crosses the edge of a window holds some of the time before the change and some after it. A window that keeps it measures the wrong hours. So a point counts only when its whole span is inside the window.
- **A null is not a zero.** Lite writes a null for a point that has no rate. Read as 0 it pulls the median down and hides a rise. The point is dropped.
- **No sample is not a quiet window.** `change-significance` answers `precondition` for an empty list, because it cannot tell a failed read from a window with nothing in it. This step can tell, so it answers for it: `not_collected`, and the check is not called.
- **A cut answer is not a short answer.** When Lite did not hold the head of a window, the points of that window are fewer, and they still look like data. The answer says so with `window_truncated` and `effective_start`, and this step reads them.
- **A failed read says which kind.** The status word of the read goes to its metric. A host that called the check on whatever it got would turn an outage into a verdict.

## Input

| Field | Required | Meaning |
|---|---|---|
| `windows` | Yes | `baseline`, `current` and `confirm`. Each is `{"start": ..., "end": ...}`, ISO 8601 times with `Z` or `+00:00`. A time with no suffix, or with another offset, is a `precondition`, as in `collection-health-gate`. The windows must run in that order and must not overlap, because a point would count twice. They may touch. |
| `answers.wait_stats` | Yes | The answer of `get_wait_stats`. It picks the wait types, and holds no samples. |
| `answers.wait_trend` | Yes | An object: the answer of `get_wait_trend` for each wait type, keyed by wait type. It needs an answer for each of the top wait types. |
| `answers.query_store_duration_trend` | Yes | The answer of `get_query_store_duration_trend`. |
| `config` | No | Replaces `config.json` whole. Same fields. |

An answer is the JSON object that Lite returned. A string that holds the JSON, or a list of content blocks, is another shape: the host unwraps it first. Any field that the step does not read is a `precondition` in the input, in `windows` and in `answers`. A bad input lists every problem, not only the first.

### Where each field comes from

The paths are in the public PerformanceMonitor repository, on the checkout that this component was written against.

| Read | Field | Source |
|---|---|---|
| `get_wait_trend` | `trend[].time`, the start of a bucket, in UTC with no suffix | `PerformanceMonitor.Common/Mcp/TrendPayloads.cs:362` (`Stamp(p.BucketStart)`) |
| `get_wait_trend` | `trend[].wait_time_ms_per_second`, milliseconds waited per second | `TrendPayloads.cs:364` |
| `get_wait_trend` | `bucket_minutes`, the span of a point | `TrendPayloads.cs:358` |
| `get_wait_trend` | `wait_type`, the wait type of the answer | `TrendPayloads.cs:355` |
| `get_wait_trend` | `effective_start` and `window_truncated`, added to a data answer | `Lite/Mcp/McpWaitTools.cs:218` calls `WithDataWindowNoticeAsync`, which writes them at `Lite/Mcp/McpQueryTools.cs:2014` and `:2015` |
| `get_query_store_duration_trend` | `trend[].time`, one point for each Query Store interval | `Lite/Mcp/McpQueryTools.cs:2430`, tool at `:1582` |
| `get_query_store_duration_trend` | `trend[].elapsed_ms_per_second`, null when unrated | `McpQueryTools.cs:2433`, the null rule in the comment at `:2407` |
| `get_query_store_duration_trend` | `partial: true` on an interval that was still open | `McpQueryTools.cs:2384` to `:2389`, set at `:2439` |
| `get_query_store_duration_trend` | `effective_start` and `window_truncated` | `McpQueryTools.cs:2347` and `:2353` (`WriteDisclosure`) |
| `get_wait_stats` | `waits[].wait_type` and `waits[].total_wait_time_ms`, one total for each wait type | `Lite/Mcp/McpWaitTools.cs:62` and `:63`, the list at `:85` |

Lite writes its times in UTC with no suffix (`engines/morning-check/mc_common.py`, `parse_time` and its docstring). So a time in an answer with no suffix is read as UTC. A time with `Z` or `+00:00` is UTC too. A time with any other offset is not converted. It is a `precondition` for that metric, because an answer of another source would otherwise be mixed in. The point's `time` of a Query Store series is read as the start of the interval ("at the hour it ran", the description at `McpQueryTools.cs:1582`). The length of the interval is not in the answer, so the step reads it from the gaps: the points that start inside each window are sorted by time, and the span is the smallest gap between consecutive points of one window (#163). Every such gap must be a whole multiple of the span, within 1 second (k times the span, plus or minus 1 second), or the metric is `not_collected` with the reason "mixed Query Store interval lengths". A gap of k spans is k minus 1 intervals with no executions: Lite writes no row for an interval with no executions (`LocalDataService.QueryStore.cs`, the comment on #4765, near line 1457), so a series with a quiet interval (gaps of 60, 60 and 120 minutes) is one span of 60 minutes, and the quiet interval adds no sample. The span is the smallest gap over all the windows, so an interval length that differs between windows is judged and not mixed: hourly points in the baseline and points every 30 minutes in the current window give a span of 30 minutes, and each hourly gap is two spans (#178). The points cannot tell a changed interval from quiet intervals, and the metric is an average duration per interval, so the samples of either reading compare. A window with fewer samples than the span asks for falls to the `min_samples` rule of the check. A span so short that `min_samples` would be above 100000 (points less than 0.18 seconds apart) is `not_collected` with the reason "the Query Store interval is too short to read", because `change-significance` takes at most 100000. When no window holds two points, the metric is `not_collected` with the reason "the Query Store interval cannot be read from the answer". Rows that Lite stored before it kept the interval identity are placed at `collection_time` and not at the start of the interval (the second arm of the query in `LocalDataService.QueryStore.cs`, about lines 1430 to 1450 at the Lite checkout this was read against). The `time` of such a row is when it was collected, and a series made only of them can give a span that is not the interval, or be `not_collected` as mixed.

## The rules

1. **Which wait types.** The `get_wait_stats` rows are sorted by `total_wait_time_ms`, highest first, and equal totals go by wait type name. The first `top_wait_types` (3) are judged, in that order. The host should read the list with a limit above 3, so that a tie at the cut is decided here by name and not by the order of the answer.
2. **Which points.** A point counts in a window when `time` is at or after the window's start and `time` plus its span is at or before the window's end. A span that ends where the window ends counts. A point that overlaps a window and is not inside it is dropped as partial. A point that overlaps no window is not counted. A point that spans two windows counts in neither. A Query Store point with `partial` true is dropped as partial, although it lies inside the window. Two points with the same `time` in one answer make that metric a `precondition`: Lite groups by the time of a point, so a real answer has none. For a Query Store series the span of rule 9 is the span of every point, the last point of a window too, so it counts when its start plus the span is at or before the window end.
3. **Null.** A point whose rate is null is dropped. It is never read as 0. A value that is not a number of at least 0 or null (a string, a boolean, a negative number) is a `precondition` for the metric, not a drop, because it is not what Lite writes.
4. **A window with no sample.** The metric is `not_collected` and gets no check input. The reasons name each empty window.
5. **A window the answer does not cover.** When an answer has `window_truncated` true, a window that starts before `effective_start` is not covered, and the metric is `not_collected`, even when some points lie inside that window. A window that starts at `effective_start` is covered. An answer with `window_truncated` false is taken as it is, and so is an answer that has neither field. For those, the whole-span rule is the only guard. `window_truncated` true with no `effective_start` is a `precondition`.
6. **Too few samples.** A window with 1 to `min_samples` minus 1 samples is not empty. The metric goes to the check as it is, and the check answers `not_collected` with the decision `undecided` and the count (`change_significance.py:406` to `:408`).
7. **A failed read.** The status of the answer goes to its metric: `unavailable`, `not_collected`, `precondition` and `error` stay. `empty` is `not_collected`, because it means the store holds no sample. `invalid`, `refused` and any other word are `error` for the metric, with the word in `lite_status`. An answer that is not an object, or that has a status that is not a word, is a `precondition`. The text of Lite's message is not copied. If `get_wait_stats` itself fails, one outcome named `wait_time_ms_per_second` carries its word and no wait type is judged.
8. **The step.** `status` is the worst word of the outcomes, with a metric's `error` counted as `unavailable`: the status of the step is `error` only when the step itself cannot run. `continue` is true for every input that could be read, so the other metrics go on to the check. A refused read never stops the run.
9. **The Query Store span and `min_samples`.** The span is read from the answer ("Where each field comes from"). `min_samples` is the larger of 3 and 300 divided by the span in minutes, rounded up, so the check asks for samples that cover 300 minutes of each window whatever the interval is (15-minute points give 20, hourly points give 5, 180-minute points give 3). It is worked out for each run and put in the thresholds of that metric in place of any value of the config. When a window is shorter than `min_samples` times the span, the metric is `not_collected` with the reason "the Query Store interval is too long for the window" (a daily interval in windows of a few hours), because the check could never get that many samples. The wait metrics keep the `min_samples` of the config.

## Config

`config.json`:

| Field | Value | Meaning |
|---|---|---|
| `top_wait_types` | 3 | How many wait types are judged. |
| `waits` | `min_absolute` 50, `min_relative` 0.2, `min_samples` 10 | The thresholds of each wait metric, in ms waited per second. 24 buckets of 15 minutes in 6 hours give 24. |
| `query_store` | `min_absolute` 50 | The thresholds of the Query Store metric. `min_relative` is not set, so the check's default of 0.2 applies. `min_samples` is not set here: the step works it out from the span of the answer (rule 9), and a value given here is replaced. |

The thresholds are copied into each metric as they are, except the `min_samples` of Query Store. This step does not check them: `change-significance` does, and answers `precondition` for a bad one, with its own reasons.

## Output

| Field | Meaning |
|---|---|
| `status` | The worst word of the outcomes, with an `error` outcome counted as `unavailable`, or `precondition` or `error` for the whole input. |
| `continue` | See the table above. |
| `windows` | The three windows as read, in UTC with `Z`. `null` for a bad input. |
| `metrics` | The input of `change-significance` for each metric that is `ok`, in the order of `outcomes`. Nothing else. See "The contract with change-significance". |
| `outcomes` | One for every metric, judged or not: `name`, `status`, `reasons` (at least one) and `windows`, and `lite_status` for an `error` (the word of the read, such as `invalid`). `windows` holds, for each window, `samples` (kept), `dropped_partial` and `dropped_null`. It is `null` when the answer was not read as points. |
| `reasons` | The count of metrics that go on, then one line for each metric that is not `ok`. For a bad input, one line for each problem. |

Metric names are `wait_time_ms_per_second:<wait type>` and `query_store_elapsed_ms_per_second`. The unit of both is `ms`.

## The contract with change-significance

Each object of `metrics` is, without any change, the input of `components/change-significance/change_significance.py`, when the thresholds of the config are valid (the thresholds are not checked here, see "Config"). The check reads these fields and no others (`change_significance.py:35`, `FIELDS`). This step gives these:

| Field of the check | Given as | Check source |
|---|---|---|
| `metric` | `{"name": ..., "unit": "ms"}` | `METRIC_FIELDS` at `:36`. The unit `ms` is one of `UNITS` (`:23` to `:28`). |
| `baseline`, `current` | The kept samples, as numbers of at least 0 | Each side needs `min_samples` samples, an empty list is a `precondition` (`:158` and `:159`). |
| `confirm` | The kept samples. Always given, because the set has a confirm window | It needs `min_samples` like the other two. |
| `thresholds` | `min_absolute`, `min_relative` (waits only) and `min_samples` | `THRESHOLD_FIELDS` at `:37`. `min_samples` must be a whole number from 3 to 100000. For Query Store it is worked out here (rule 9). |

`totals` is not given, because the three reads give rates and no totals. The check refuses any field that it does not read, so this step adds none. The test pipes the clean case to the real script and checks that a rise in both windows is `regression`, that a flat metric is `no_change`, and that a metric with a thin window is `not_collected` and `undecided`.

A host step calls the check for each object of `metrics` and takes the exit code for nothing (the check exits 1 for `regression`, `watch` and `undecided`). The metrics in `outcomes` that are not `ok` have no object. The next step must list them as not judged.

## Use

The windows of a real set are T minus 24 h to T minus 12 h, T to T plus 6 h and T plus 6 h to T plus 12 h, where T is the change time. The cases use windows of 5 hours, so that the lab data stays short. Run:

```
python components/change-samples/change_samples.py set.json
```

The input is read from the named file, or from standard input. It is read as bytes in UTF-8, or in UTF-16 when it starts with a byte order mark, and the output is ASCII on every host. The exit code is `0` when `continue` is true and `1` otherwise, so an engine that branches on it fails closed.

A short example, with one wait type and one point inside each window (bucket of 30 minutes, test values):

```json
{
  "windows": {
    "baseline": {"start": "2026-03-09T03:00:00Z", "end": "2026-03-09T08:00:00Z"},
    "current": {"start": "2026-03-10T03:00:00Z", "end": "2026-03-10T08:00:00Z"},
    "confirm": {"start": "2026-03-10T08:00:00Z", "end": "2026-03-10T13:00:00Z"}
  },
  "answers": {
    "wait_stats": {"waits": [{"wait_type": "CXPACKET", "total_wait_time_ms": 9000000}]},
    "wait_trend": {"CXPACKET": {"wait_type": "CXPACKET", "bucket_minutes": 30, "trend": [
      {"time": "2026-03-09T03:00:00.0000000", "wait_time_ms_per_second": 101},
      {"time": "2026-03-10T03:00:00.0000000", "wait_time_ms_per_second": 102},
      {"time": "2026-03-10T08:00:00.0000000", "wait_time_ms_per_second": 103}]}},
    "query_store_duration_trend": {"status": "not_collected", "message": "This engine cannot run Query Store."}
  }
}
```

The output has `status` `not_collected` and `continue` true. `metrics` holds one object, for `wait_time_ms_per_second:CXPACKET`, with one sample in each window and the wait thresholds. `outcomes` also lists `query_store_elapsed_ms_per_second` as `not_collected`, and it has no object in `metrics`.

## What the step does not catch

- **A wrong unit or a wrong window.** The step trusts the windows it is given. The host computes them from the change time (#147, section 1).
- **A Query Store `time` that is not the start of the interval.** The step reads it as the start, from the description of the tool. If the store writes the end, every point is shifted by one interval.
- **A tie at the cut of `get_wait_stats`.** If the host reads the list with a limit of 3, Lite's own order decides which tied wait type is in the answer.
- **A truncation that Lite does not report.** `window_truncated` is Lite's own verdict, with a slack. A head shorter than the slack is not reported, and the whole-span rule and the sample counts are then the only guards.
- **Thresholds that are wrong in value.** They are checked by `change-significance`, not here.
