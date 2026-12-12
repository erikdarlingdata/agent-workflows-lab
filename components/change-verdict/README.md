# change-verdict

Says what one change did, from the gates, the samples and the checks, by fixed rules, first match. No model gives the verdict or changes it.

| Field | Value |
|---|---|
| Kind | Fixed step. It reads only its JSON input and makes no call to Lite or to the ledger. |
| Input | One JSON object: `server`, `as_of`, `set` (one entry of `change-candidates` `sets`), `gates` (the two gates of step 8), `samples` (the output of `change-samples`), `results` (the output of `change-significance` for each metric of `samples.metrics`) and `server_start`. See "Input". |
| Output | One JSON object: `status`, `continue`, `verdict`, `rule`, `reasons`, `per_metric`, `restart`, `listed`, `finding`, `check_finding` and `page`. See "Output". |
| Status words | `ok` for every input that could be read, whatever the verdict. `precondition` when the input is not the shape (a field missing or of another type, a set that is `too_recent`, a gate that contradicts itself, a result for a metric that was not checked, a time with no UTC offset). Every problem is listed, not only the first. `error` only when the step itself cannot run. The step never returns `empty`, `unavailable` or `not_collected`: a read that failed is an input of this step, and it makes the verdict `could not check`. |
| `continue` | True when the agent step may run: the rule that decided trusts the data, so there is a `finding`. False for a verdict from `not_placed`, `gate_failed` or `restarted`, and for `precondition` and `error`. The flow still runs `change-note` for every set that got `go` (CR5). The exit code is `0` when `continue` is true and `1` otherwise. |
| Changes | Nothing. |
| Permissions | None. |
| Time limit | None of its own. It does no I/O apart from its input, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/change-verdict/test_change_verdict.py`. Each case in `cases.json` holds an input (or a base case with edits) and the result it must get. It plants 56 defects, one at a time, and fails when the case that names a defect does not catch it. |

## Lesson

A change review ends in one word, and the word must not depend on who wrote the prose. `regression`, `watch` and `no effect` come from `change-significance`, one metric at a time. This step combines them, and it also says `could not check`, which is not a mild form of `no effect`.

- **Not checked is not clear.** A metric that has no result, a failed read or an undecided check never gives `no effect`. The verdict is `could not check`, and it lists any `watch` it also saw.
- **A failed gate decides before any number does.** When the collector did not run in a window, the samples of that window are not data. A regression read from them is not reported.
- **A restart is not the setting.** For a value that takes effect at a restart, the current window starts with an empty plan cache and cold memory, and the wait counters start again. A rise there can be the restart (CR12, from field-2's review of #147). The note still lists the medians, and the verdict says `could not check` with the reason "The server restarted in the window."
- **The model explains and never decides.** The agent receives the verdict in its input. The verdict line of the note comes only from this step.

## Input

| Field | Required | Meaning |
|---|---|---|
| `server` | Yes | The server of the run, as text. It goes into the finding. |
| `as_of` | Yes | The end of the run window, an ISO 8601 time in UTC with `Z` or `+00:00`. A time with no offset, or with another offset, is a `precondition`: the host converts first. |
| `set` | Yes | One entry of `sets` of `change-candidates`: `change_key`, `source`, `change_time`, `state`, `reason`, `rows` and `windows`. `state` is `ready`, `too_old` or `cannot_place`. A `too_recent` set waits and is never given to this step (`precondition`). A set that is not `ready` needs a `reason`, the one `change-candidates` gave. |
| `gates` | For a `ready` set of source `server_config` (a ready set of another source is not judged, so it needs none) | `baseline` and `current_confirm`, the two gates of step 8. Each is `{"status": ..., "continue": ...}` and `continue` must be true exactly when `status` is `ok`, as in `change-candidates`. |
| `samples` | For a `ready` `server_config` set whose gates did not fail | The output of `change-samples`: `status`, `continue`, `outcomes` and `metrics`. Only the names of the metrics are read, and they must be the outcomes that are `ok`, in order. When a gate failed the host may leave it out. |
| `results` | Same | A list with the output of `change-significance` for each metric of `samples.metrics`. A result carries `metric.name`, `status`, `decision`, `reasons` and `stats`. The host puts the name into a result that has none, and writes a crash or a timeout as `{"status": "error", "decision": "undecided"}`. A check ties the two together: only `ok` decides, and every other status is `undecided`. A result for a metric that was not passed to the check is a `precondition`. A metric with no result is read as `undecided`. |
| `server_start` | For a `ready` `server_config` set | The start time of the SQL Server instance, in UTC, or `null` when the host could not read it. The key must be there, so a host that forgot it is refused. See "Where the start time comes from". |

For a `ready` set of source `server_config`, every row must carry `requires_restart` and `is_dynamic`, each as `Yes` or `No`, as Lite writes them (`Lite/Mcp/McpConfigHistoryTools.cs:87`, from `RequiresRestartDisplay`, `PerformanceMonitor.Common/ConfigChangeDiff.cs:87`, and `DynamicDisplay`). A row that does not is a `precondition`, because a missing flag must not read as a setting that needs no restart. Each row also needs a `previous_capture_time` that reads as a UTC time with a `Z`, a `+00:00` or no offset (Lite writes none, and it is UTC), because the span in which a server start counts begins there. A row that has none is a `precondition`: `change-candidates` places no set without one.

A row asks for a restart when `is_dynamic` is `No` or `requires_restart` is `Yes`. `requires_restart` alone is not enough. Lite writes it `Yes` only while a restart is still to come (`is_dynamic` false and the configured value different from the one in use, `ConfigChangeDiff.cs:86`), and `change-candidates` skips a row whose in-use value did not change, so that row never reaches this step. After the restart Lite writes `requires_restart` `No` and `is_dynamic` `No`, and that row, with a changed in-use value, is the change that took effect at a restart. Lite writes `is_dynamic` `No` also when it does not know, so such a row reads as a restart, which is the safe side. Rows of `database_config` and `trace_flags` are not judged (rule 1).

### Where the start time comes from

Lite has no MCP tool that gives the instance start time, in the PerformanceMonitor checkout this was written against (`dev`, merge of PR 9866). `get_server_properties` (`Lite/Mcp/McpServerInfoTools.cs:14`, payload at `:45` to `:77`) lists edition, version, CPU, memory and the clock, and no start. Lite does read it: `sqlserver_start_time` from `sys.dm_os_sys_info` at connect (`Lite/Services/ServerManager.cs:82` and `:83`, read at `:929` to `:934`), and the `server_properties` store column of the same name (`Lite/Database/DuckDbInitializer.cs:2543`, read at `Lite/Services/LocalDataService.FinOps.ServerProperties.cs:120`, with the UTC value `SqlServerStartUtc` at `Lite/Services/LocalDataService.FinOps.cs:416`). Only the FinOps window uses them. Darling has a tool: `get_finops_inventory`, field `sqlserver_start_time_local` (`Darling/PerformanceMonitor.Darling.Service/Mcp/DarlingMcpFinOpsInventoryTools.cs:170`), which is on the server's own clock and has no `server_name` parameter.

So this step takes the time as an input and reads no tool. The host passes `null` for a Lite run until PerformanceMonitor adds the start to `get_server_properties`. A `null` is not a restart: a row that is not dynamic, or that says it needs a restart, still gives `could not check`, and the note says that the start time was not read. A server start that is not a row's setting, in the span of rule 3, is caught only when the host passes the start time.

## The rules

The rules run in this order. The first that matches gives the verdict.

| # | Rule | Matches when | Verdict | Agent |
|---|---|---|---|---|
| 1 | `not_placed` | The set is `too_old` or `cannot_place`: nothing was sampled, and the reason of `change-candidates` goes into the reasons. Or the source is not `server_config`: only `server_config` changes are judged (CR1), and the reason is the scope line of `change-note`. | `could not check` | No |
| 2 | `gate_failed` | Either gate has `continue` false (#147, rule 1). | `could not check` | No |
| 3 | `restarted` | A row asks for a restart (`is_dynamic` `No` or `requires_restart` `Yes`), or `server_start` is from the earliest `previous_capture_time` of the rows to the end of the confirm window (CR12). The span holds its start and not its end. A start between the last capture before the change and the change can be where the value came from, and it empties the cache the current window reads. The reason is "The server restarted in the window." `per_metric` still lists the medians. | `could not check` | No |
| 4 | `regression` | A metric is `regression`. | `regression` | Yes |
| 5 | `undecided` | A metric is `undecided`, has no result, or was not judged (a `change-samples` outcome that is not `ok`), or `change-samples` did not run. The reasons also list any `watch`. | `could not check` | Yes |
| 6 | `watch` | A metric is `watch` or `two_shapes`. | `watch` | Yes |
| 7 | `no_effect` | Nothing above matched. The reasons list the metrics that improved. | `no effect` | Yes |

Rules 1 to 3 give no agent because the data cannot be trusted, so there is nothing to explain. The design says "no agent" only for a failed gate, so the same for a set that was not placed and for a restart is a choice made here, and easy to change in `NO_AGENT`. CPU is never judged (`change-samples` has no `percent` unit), so it is not a not-judged metric here. `change-note` names it on every note.

## Output

| Field | Meaning |
|---|---|
| `status`, `continue` | See above. |
| `verdict` | `regression`, `watch`, `no effect` or `could not check`. `null` when the status is not `ok`. |
| `rule` | The rule that matched: `not_placed`, `gate_failed`, `restarted`, `regression`, `undecided`, `watch` or `no_effect`. |
| `reasons` | The lines that say why, one for each metric or gate that decided. |
| `per_metric` | One entry for every metric of `samples.outcomes`, judged or not, in its order: `name`, `unit`, `judged`, `status`, `decision` (`null` when not judged), `reasons` (the check's, as they are), `medians` (`baseline`, `current`, `confirm`, each a number or `null`), `change_absolute`, `change_relative`, `confirm_change_absolute` and `confirm_change_relative`. A metric with no result is `judged` true with decision `undecided`. |
| `restart` | `flag` (a row asks for a restart), `flagged_settings`, `start_in_window` (the start is in the span of rule 3), `server_start` (a UTC text or `null`) and `counted_from` (the start of the span: the earliest previous capture, or the start of the current window when that is earlier). |
| `listed` | `watch` (the metrics that are `watch` or `two_shapes`, for a `could not check`), `improvement` (for a `no effect`) and `not_judged`. |
| `finding` | For the agent step, or `null`. `id` (`change-` and the first 16 digits of the key), `kind` `change`, `server`, `window_start` (`as_of` minus 48 hours), `window_end` (`as_of`) and `detail`, a JSON text with the verdict, the source, the time, the rows, the windows and each metric's decision. It has no `source` field, so the agent is not asked for a `verdict`. |
| `check_finding` | The record that `morning-check-check-input` takes as its `finding`, or `null` exactly when `finding` is `null`: `{server, data, investigate}`, with the `server` of the run, `page` as `data` and `{finding}` as `investigate`. A flow file passes this one path, because a file has no expressions and cannot build the nesting (#147 part 10c). |
| `page` | What the agent may quote and the number check reads as data: the server, `as_of`, the key, the source, the time, the rows, the three windows, the gates this step read (`null` when it was given none), the verdict, `restart` and `per_metric`. Quoted medians and window times are data. `change-note` compares the server, `as_of`, the key and the gates with it. |

## Use

```
python components/change-verdict/change_verdict.py verdict-input.json
```

The input is read from the named file, or from standard input, as bytes in UTF-8 or UTF-16 with a byte order mark. The output is ASCII on every host. The cases in `cases.json` are the examples: the `lab-f` regression (`cost threshold for parallelism` from 50 to 5, with a regression in `CXPACKET` and Query Store elapsed time) and the edits that turn it into every other verdict, including the same change with `requires_restart` `Yes`.

## What the step does not catch

- A restart before the earliest previous capture, or in the baseline window, is not a restart here.
- Only the last start of the instance is known. Two restarts in the windows read as one. A restart after the end of the confirm window and before the run also hides a restart inside the span, because only the last start is known.
- A set whose metrics list is empty (`change-samples` says `ok` and lists no outcome) is `could not check`: nothing was checked. The merged `change-samples` always lists the Query Store outcome, so it does not write that.
- The step does not check the medians against the samples. `change-significance` did that.
