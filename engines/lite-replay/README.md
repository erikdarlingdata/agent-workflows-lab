# lite-replay

A recorded Lite. A small MCP server that answers the Lite tool calls of the morning check from one authored night, so an engine that cannot reach Lite or the lab's test servers can still run the same night. Every engine that points at it reads the same data, so the reports of different engines can be compared finding for finding.

Everything it holds is test data. Python 3.10 or later, standard library only, nothing to install. It listens on 127.0.0.1 only.

## Start it

The commands say `python3`, which is what Linux and macOS call Python. On Windows write `python` where they say `python3`.

```
python3 engines/lite-replay/lite_replay.py
```

The first line says the night, the number of tools and the address:

```
lite-replay: night lab-night-1, 31 tools, listening on http://127.0.0.1:5161/ (test data only)
```

| Flag | Default | Meaning |
|---|---|---|
| `--port` | `5161` | The port on 127.0.0.1. Lite uses 5151, the step runner 5199 and n8n 5678, so leave those alone, except that 5151 is right when Lite is not running, as "First run" in `engines/n8n/README.md` does. |
| `--night` | `lab-night-1` | The folder under `engines/lite-replay/nights/` that answers the calls. It is a plain name (letters, digits, `_`, `.` and `-`, and not `.` or `..`), not a path. A name that is not plain, or a folder with no recording in it, stops the start with a message. |
| `--state-file` | none | An incident night only (see "The incident night"): the JSON file that holds the claim and the report, so two replays share them. With none, the state is held in memory, one for each process. |
| `--submit-file` | none | An incident night only: the file that gets the arguments of the first accepted `submit_investigation_report`. With none, nothing is written. |

## Point an engine at it

**The step runner.** In the `config.json` that the runner reads (`engines/step-runner/config.json`, or the file you give with `--config`), set the address and a token command. The replay accepts any token, but it needs a `Bearer` header, so the runner's token command must print something:

```json
{
  "lite_mcp_url": "http://127.0.0.1:5161/",
  "lite_token_command": ["python3", "-c", "print('lab-token-7')"]
}
```

The token command runs as it is written, and the runner changes `python` only in the commands of `steps.json`. On a box that has no `python3`, write `python` or the full path of Python in the command, or the step says `the Lite token command did not run: FileNotFoundError` and every log read is `unavailable`. On Windows, write `python` or the full path even when `python3` seems to exist, because `python3` is often the Microsoft Store alias, which runs, prints no token and exits non-zero. The step then says `the Lite token command gave no token (exit code N)`, with the exit code of the alias in place of N, instead, and every log read is `unavailable` as well.

`read_collection_log` and the agent step both read these two keys, so one change points both.

**n8n.** The MCP Client steps of `morning-check.generated.json` call `http://127.0.0.1:5151/` through the relay of `engines/n8n/lite-relay.js`. The relay listens on the port that it forwards to. With no Lite running on this machine, start the replay with `--port 5151` and the workflow needs no change (see "First run" in `engines/n8n/README.md`). Only when Lite itself runs on 5151, start the replay on another port such as `5161`, start the relay with `LITE_MCP_PORT` set to that port, and change the endpoint of the MCP Client steps in your copy of the workflow to the same port, as in `http://127.0.0.1:5161/`. On Linux with host networking (see "Linux" in `engines/n8n/README.md`) there is no relay: n8n shares the network of the host, so the MCP Client steps reach the replay at `http://127.0.0.1:5151/` directly. When Lite runs on 5151 there, start the replay on another port and change the endpoint of the steps to that port, with no relay. The credential of those steps can hold any value as the token.

**Another engine.** Use the transport "Streamable HTTP" with the address above and a bearer token of any value.

## The night

The window is fixed: it ends at `2026-01-15T06:00:00Z` and is 12 hours long, as `window_hours` of `engines/morning-check/config.json` says. The replay does not move the times to today, so run the morning check for that window. The step `morning-check-run-window` takes `window_end` as an input for a window to run again, and the n8n webhook takes the same field:

```
{"window_end": "2026-01-15T06:00:00Z"}
```

The replay holds the window in `nights/lab-night-1/night.json` (`as_of`, `hours_back` and the `query_id` of the one query that the night is about: no tool takes it, because Lite's `get_query_duration_trend` and `get_query_store_duration_trend` sum across every query), and it answers a read only for that window. A call to a tool whose input schema has `as_of` or `hours_back` must send the recorded values. Another `as_of`, another `hours_back`, or one that is missing or does not parse, gets an error result (`isError` true) whose text names the window of the night, so a model that asked for 24 hours reads the text and asks again. `as_of` is compared as an instant, so `2026-01-15T06:00:00Z`, `2026-01-15T06:00:00+00:00` and `2026-01-15T01:00:00-05:00` are one value, and a time with no offset is not an instant. A call with no `as_of` gets the error, and the reason is that Lite reads a missing `as_of` as now, which is not the night. Without this check, a wiring that reads the wrong window would get the answer of this night, and the report would say "nothing found" for a night that it did not read. The two duration trends take Lite's parameters and no `query_id`: a `query_id` is refused as an unknown argument (#204), a `database_name` that names a database is told that the night holds the trend over every database, and a `bucket_minutes` of `get_query_duration_trend` other than 60 is told that the night holds the hour. A call with no `bucket_minutes` is read as Lite reads it: sized to the window (5 minutes for the night's 12 hours, the same choice as for `get_wait_trend`), so it is told that the night holds the hour too, and gets the recording only for a window where Lite's choice is 60. A `database_name` is blank when .NET's `IsNullOrWhiteSpace` says so, which differs from Python's `strip` for U+001C to U+001F: those four are a database name, and are told that the night holds every database.

The steps of the morning check send exactly this window: the first page of `get_collection_log` (`as_of` is the end of the window, `hours_back` its length), and the n8n reads of blocked process reports, deadlocks and Query Store regressions. `get_collector_schedules`, `get_server_config`, `get_query_store_health` and `list_servers` have no window argument and are not checked. A read that a model makes in the investigation step must send the same window, or it gets the error and asks again.

**Log windows (G6c of #147, part 9a).** `Replay(..., log_windows=True)` also answers `get_collection_log` for a window inside the night: `as_of` and `hours_back` (a whole number of hours, 1 or more) whose start and end are both inside the night's window, and not the night's window itself, which the recording answers as before. The answer is cut from the night's recording as Lite cuts it: the runs from the start to the end of the window with both edges in, newest first, at most `limit` (default 200), with `run_count`, `truncated`, `window_truncated`, `effective_start` and the newest and oldest times made again. A window with no run gets Lite's `empty` envelope. A window outside the night still gets the error. The option is off by default, so every other test keeps the one window. Only the change review driver (`engines/change-review/tests/flow_driver.py`) turns it on, for the gate windows of `change-review-read-samples`.

`night.json` also holds `captured_at`, the time inside the window when the night's state was read (`2026-01-15T05:30:00Z`, the time of the Query Store snapshot), and the answer of `get_server_config` gives it back as its `captured_at`, the name that `get_query_store_health` gives the time of its state. The blocking control of the morning check takes the read time of the blocked process threshold from there. A live Lite gives no read time, so the control takes the clock of the step, and a rerun the next morning reads the threshold after the window and puts blocking in "could not check" (#471). A recorded `get_server_config` answer that holds its own `captured_at` keeps it: that is when its state was read, and the control judges it, so a recorded read after the window reads as late. The replay refuses at start a night whose `captured_at` is missing, is not a time with an offset in the form that the morning check reads (`mc_common.parse_time`: `2026-01-15T05:30:00Z`, with a fraction or an offset such as `-05:00` allowed, the same answer on every Python), or is outside the window.

The replay does not page, because every log of the night fits in one page.

Five servers, `lab-a` to `lab-e`. The collectors run every 10 minutes, and `query_store` every 60 minutes, as `get_collector_schedules` says.

| Server | What the night holds | What the morning check does with it |
|---|---|---|
| `lab-a` | A CPU regression in `StackOverflow2013`: the query with id 4021 changed its plan (311 to 312) at 02:40 and went from 42.5 ms to 1310.4 ms of CPU for each run. The query text is whole, and has no parameters. | The gate passes. The Query Store read gives one finding, `cpu_regression-lab-a`, with a query that the approval branch can take to the fix test. |
| `lab-b` | Blocking: two blocked process reports at 02:14 and 02:31, one session holding an update on `dbo.Users` with its transaction open. The blocked process threshold is 5 seconds, read at 05:30 (`captured_at`). | The gate passes. The blocked process read gives one finding, `blocking-lab-b`, on any day the replay runs, because the threshold is placed by its read time and not by the clock. |
| `lab-c` | Clean. Every collector ran all night, and the three reads are empty. | The gate passes. All three categories are in `nothing_found`. |
| `lab-d` | Collection is stale. Every collector stopped at 01:20. | The gate says `not_collected` and stops the server. The reads are skipped, and all three categories are in `could_not_check`. The night holds no recording of the blocked process, deadlock, Query Store regression, server config or Query Store health reads for it, so a wiring that reads them anyway gets the no-recording error and not "nothing found". |
| `lab-e` | Clean, as `lab-c`. | As `lab-c`. |

The finding ids come from `build_findings`, so with the five servers, through the steps on any day, the night gives two findings (`cpu_regression-lab-a` and `blocking-lab-b`), ten empty reads that count as "nothing found" (all three categories on `lab-c` and `lab-e`, the deadlocks of `lab-a` and `lab-b`, the blocking of `lab-a` and the Query Store of `lab-b`), and three "could not check" entries for `lab-d`.

## What the tools of a night count

The night tells one story, and each tool tells it with its own count:

- `lab-a`: query 4021 runs on plan 311 from 18:00 to 02:40 (1800 runs at 42.5 ms) and on plan 312 from 02:40 to 06:00 (1750 runs at 1310.4 ms). `get_query_store_regressions` reports the two periods (42.5 ms and 1310.4 ms an execution, ratio 30.83). `get_top_queries_by_cpu` for the 12 hours sums both periods, so it gives 3550 runs, 2369700 ms of CPU and a 667.52 ms average, not the 1310.4 ms of the regression. The two duration trends bucket by hour, so the hour that starts at 02:00 has two rows, 200 runs on plan 311 and 175 on plan 312 (the last 20 minutes). `get_cpu_utilization` gives that hour as 35.7 percent, the mean of 40 minutes at 18 percent and 20 at 71.
- `lab-b`: the two blocked process reports wait 41200 ms and 63500 ms, 104700 ms in all, and both fall in the 02:00 hour. `get_object_locking` and `get_lock_wait_trend` (summed over its hours) give that 104700 ms, `get_wait_stats` gives it as `LCK_M_S`, and `get_blocking_trend` gives 2 blocked sessions in the hour. `get_blocking_stats` counts 2 reports, and its `max_wait_ms` is the longest single wait, 63500 ms, not the total.
- `get_wait_stats` totals the 12 hours, and `get_wait_trend` gives one wait type's rate (`wait_time_ms_per_second`) in buckets, as Lite does (#185): `wait_type` is required, `bucket_minutes` is optional, and a recording is keyed `<server>/<wait type>` (`lab-b/LCK_M_S`). Every wait type that `get_wait_stats` holds for a server (all five servers) has one, so the points of a wait type, rate times bucket length, sum to its total, to the 3 places a rate is rounded to. The night holds the one width of bucket that Lite chooses for its 12 hours, 5 minutes. A call with no `wait_type`, or with a `bucket_minutes` that Lite refuses (not a whole number from 1 to 1440, or more than 1500 points), answers `invalid`. A wait type that the night does not hold, on a server that it does, answers `empty` in Lite's words, with `hints.collected_wait_types` (the wait types that have data, heaviest first). `server_name` is optional for `get_wait_stats` and `get_wait_trend`, as in Lite (#188): a night whose `list_servers` holds one server answers for it, and a night with several answers `invalid` and lists them. A width that is valid and is not the one held gets an error that names the width. `make_standard_trends.py` writes `nights/lab-night-1/get_wait_trend.json`. The incident night holds no wait recordings, so it answers `invalid` for a call with no `wait_type` and the no-recording error for the rest.

## What is in a night folder

`nights/<night>/<tool>.json`, one file for each tool of `tools.json`. A file maps a key to the text result of the tool. The key is `<server_name>/<collector_name>` for a call that names a collector (`get_collection_log`, `get_collector_schedules`), else `<server_name>`, else `_` for a tool with no server argument (`list_servers`). A value that is text is the answer as it is, and any other value is written out as JSON.

A call with no recording answers a tool result with `isError` true, whose text names the tool and the server, for example `no recording of get_query_store_health for server lab-d in night lab-night-1`. It is never an empty result. A tool that `tools/list` does not hold answers the JSON-RPC error -32602.

`night.json` in the same folder is not a recording. It holds the window of the night (see above), and a night with no `night.json`, or with one that holds no `as_of` with an offset and whole `hours_back` and `query_id`, is refused at start. A `server_name` or `collector_name` that holds a `/` gets the no-recording error, because the keys of a night are built from them and a `/` would let one key form answer for the other (a `server_name` of `lab-a/deadlocks` is not the deadlocks log of `lab-a`). A collector that a night does not hold, such as `bogus` for `lab-a`, gets the same error for `get_collection_log` and `get_collector_schedules`, which have no key for a server alone.

**Host.** The replay answers 400 to a request whose `Host` header is not `127.0.0.1` or `localhost`, with or without a port, for every method. Lite does the same (the relay `engines/n8n/lite-relay.js` says so), so an engine that works here works against Lite. The files of the lab describe only a `Host` check for Lite and none of `Origin`, so the replay checks `Host` and not `Origin`. The step runner is the one that also refuses an `Origin`.

`tools.json` holds the 31 tools of the morning check and of the investigation step: the MCP Client steps of the n8n workflow, the Lite read of `read_collection_log.py` and the allow list of `components/investigation-step/tools.json`. The last four of the allow list, `get_server_config_changes`, `get_database_config_changes`, `get_trace_flag_changes` and `get_memory_trend`, are reads of change review (#147). The morning check never calls them and `lab-night-1` records an `empty` answer for each server, but the step runner refuses a step whose allow list names a tool that Lite does not serve, so the list holds them. A tool of the allow list that the night has nothing for on a server (such as the trend of a server with no blocking) answers an `empty` envelope.

## The incident night

`nights/lab-incident-1/` is the night of the on-call flow (#126, part 5, #132). It is one blocking incident on the server `lab-f`: session 57 holds a row lock on `dbo.Users` in database `StackOverflow2013` in an open transaction, four sessions wait on it between 14:06 and 14:12 on 2026-02-03, the alert `Blocking Detected` fires at 14:10:20 and opens one request of the family `blocking`, and the request is claimed at 14:21. All the names and numbers are made up for the lab, in the style of StackOverflow2013 and of the system views, and none of them is read from a real Lite. The reads agree with each other: the four blocked process reports, the totals of `get_blocking_stats` (4 reports, longest wait 67300 ms, one blocker), `get_object_locking` (4 lock waits, 141700 ms on `dbo.Users`), and the collection log of the three collectors of the family (`blocked_process_report`, `dmv_blocking_snapshot` and `deadlocks`, every 10 minutes, with `get_collector_schedules` for each). The blocking is over by 14:12, so the 14:20 run of the snapshot finds nothing.

A night is an incident night when its folder holds `investigation.json` (`request_id`, and `reported_at`, the time that the list gives as `reported_at` once a report is in). Then `tools/list` holds the 30 tools of the morning check and, after them, the three of `tools-investigation.json`: `list_investigation_requests`, `claim_investigation_request` and `submit_investigation_report`. The night must record each of the three under the key `_`, and the replay refuses at start a night whose recordings do not agree (the list must hold the request once and open, the claimed answer must name it with a `claim_id`, a `lease_until` and a `claim_count`, the reported answer must say `reported`). `lab-night-1` has no `investigation.json`, so its `tools/list` (30 tools) and every answer of it are what they were, and a call to one of the three there is `-32602` unknown tool.

The window of the night is the window of the investigation: `night.json` has `as_of` 2026-02-03T14:21:00.000000Z, which is the claim time, and `hours_back` 1. The claim answer has no field named for the claim time. Its brief has `composed_at`, the time the brief is composed at the claim, and `lease_until` is the claim time plus the lease. The recording has `composed_at` equal to `as_of` (as text, so an agent that copies it into a read asks for the recorded window), and the `next_calls` of the brief carry that window.

What the three tools do (the shapes are Lite's, from `Lite/Mcp/McpInvestigationTools.cs` and `PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs`):

| Call | Answer |
|---|---|
| `list_investigation_requests` | The recorded request, with the filters `state`, `server_name` (exact, then partial), `family` and `limit` as Lite has them, and the answer `{status, message, requests_returned, truncated, requests}` (`status` is `empty` with an empty `requests` list when nothing matches). A filter value that Lite refuses is `invalid` with `hints.parameter`. The row follows the state: after the claim it is `claimed` with `claimed_by` (the `agent_id`), `lease_until` and `claim_count`, and after the report it is `reported` with `reported_at` from `investigation.json`. |
| `claim_investigation_request` | The recorded `claimed` answer (with `claim_id`, `lease_until`, `claim_count`, `brief_format`, `report_formats` and the `brief`) the first time. `already_claimed` after, with no `claim_id`, and `not_open` ("The request is not open to a claim: reported.") once the request is reported, as Lite's store answers a reported request (`Lite/Database/DuckDbInvestigationStore.cs:597`, text from `InvestigationToolCore.ClaimMessage`, line 699). `not_found` for a request id that is not the request, `invalid` for an `agent_id` that is not 1 to 64 of `A-Za-z0-9._:-`, `unsupported_format` for a `brief_format` that is not 1. The recording expects the `agent_id` `lab-oncall`, as every recorded run of the flow sends it. Any valid name is taken, and shows as `claimed_by`. A renewal (a `claim_id` in the call) is not modeled. |
| `submit_investigation_report` | The recorded `reported` answer the first time (`proposed_note` is `pending` when the call has a note, else null), and the arguments of that call written to the file of `--submit-file`. `already_reported` after, and the file is not touched, so it keeps the first arguments. Before that it checks the call in Lite's order (`Lite/Mcp/McpInvestigationTools.cs`, `SubmitAsync`, lines 326 to 388): `unsupported_format` for a `report_format` that is not 1, then `refused` for a size cap, then `invalid`, then the request: `not_found` for another request id, `already_reported` for a request that holds a report, `lease_lost` when no claim holds the request or the `claim_id` is not the claim (the store's order, `Lite/Database/DuckDbInvestigationStore.cs:689` to `696`). `refused` is Lite's `InvestigationToolCore.CapProblems` (`PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs:212`, caps at lines 47 to 63): `root_cause` over 8000 characters, `evidence` over 50 items, a string value in evidence over 1000 characters, or evidence over 32768 bytes as PostgreSQL prints it. The answer names the first one in `hints` (`parameter` and `cap`) and lists every one in the message. Lengths are counted in UTF-16 code units as Lite counts them (an emoji is two), for these caps and for the caps of `summary` (4000) and `proposed_note` (2000) that `invalid` lists. Evidence with a `NaN`, `Infinity` or `-Infinity` literal is not JSON, as Lite's parser has it, so it is `invalid`. `invalid` lists every problem at once (verdict, root_cause, summary, evidence as a JSON array of `{tool, arguments, key_numbers, basis}`, proposed_note, an `action_proposals`, a `report_format` that is not a whole number). The byte count follows Lite's counting by Unicode category, and Python's tables can differ from .NET's for a character that only one has. Not modeled: the cap on `queries_run`, and `links`, `family_of`, `queries_run` and `follow_up_at` themselves: those arguments are taken and written to the file as they came. |

The state is the claim and the report. Without `--state-file` it is held by the process, one per replay, so a fresh server starts clean. With `--state-file <path>` it is the JSON file `{"claim": null or {agent_id, claim_id}, "report": null or {claim_id}}`, read at every call, so two replays that get the same file share it, one replay at a time: a second replay or process takes the file only after the first has stopped. The file has no lock, and the lock inside a replay covers that replay only. A write is atomic (a temp file in the same folder, then `os.replace`), so a read never sees a half-written file. A file that is not JSON, including one nested too deep, is refused at start. `--submit-file <path>` is where the first accepted submit is written (the arguments as JSON). With none, nothing is written and the answer is the same. Both flags are for an incident night only: the replay refuses them for a night with no `investigation.json`.

**Between cases.** A case that needs a clean claim and a clean submit starts a fresh replay (a new `Replay` of the test, or a new `lite_replay.py` process) with no state file, or with a state file and a submit file that do not exist yet: a path inside a folder of its own for each case. Deleting both files between two calls does the same to a running replay that was started with them. A case that wants to check that a second run is safe starts its second run against the same replay, or against a second replay with the same state file, with calls made in turn and never at the same moment.

The state does not follow the clock. A lease does not lapse, a request does not expire, and the claim limit of three is not modeled: the request is claimed once.

## The change night

`nights/lab-change-1` is the night of the change review (#147, #174). It is a night folder that also holds `change.json`, as an incident night holds `investigation.json`: the file is the opt-in. A night with no `change.json` has no agreement checks at start. The marker adds no tool and changes no answer: the four change reads and the `wait_type` of `get_wait_trend` are in `tools.json`, so every night lists the same tools.

The night is made up. One server, `lab-f`, has one recorded change: `cost threshold for parallelism` went from 50 to 5 at 2026-03-09T20:00:00Z, and the capture before it was at 19:00:00Z. The run window is the 48 hours that end at 2026-03-10T12:00:00Z (`night.json`, `query_id` 5101). With that window the change is `ready` (it is more than 12 hours and 15 minutes before `as_of`, and less than 24 hours). The windows of the review are then 2026-03-08T20:00 to 2026-03-09T08:00 (baseline), 2026-03-09T20:00 to 2026-03-10T02:00 (current) and 2026-03-10T02:00 to 2026-03-10T08:00 (confirm). The numbers are made up, and `make_change_night.py` writes them: `CXPACKET` goes from about 100 to about 400 ms waited per second at the change and stays there, `SOS_SCHEDULER_YIELD` (about 300) and `PAGEIOLATCH_SH` (about 150) and the Query Store series (about 120 ms per second, one point per hour) do not move. Read through `components/change-samples` and `change-significance`, the night gives one `regression` and three `no_change`.

| What the marker does | Detail |
|---|---|
| `tools/list` | Nothing: there is no `tools-change.json` (#185). `get_server_config_changes`, `get_database_config_changes`, `get_trace_flag_changes`, `get_memory_trend`, `get_server_properties` and `get_wait_trend` with its `wait_type` are in `tools.json`, with the parameters, required list and description of Lite's tools, so one definition serves every night. |
| The wait type key | Nothing: every night keys `get_wait_trend` `<server>/<wait type>` (see the night above), and this one holds `lab-f/CXPACKET` and two more. The change night holds its own width, 15 minutes for its 48 hours. |
| The start time | `get_server_properties` (in `tools.json`, with an optional `server_name` argument that defaults to the one enabled server of the night, as the other tools do) answers for the server of the night with `server_name`, `captured_at` (the `captured_at` of `night.json`) and a top-level `sqlserver_start_time`, the `server_start` of `change.json` as a UTC time with `Z`, or null when the marker has none (#191, the shape that PerformanceMonitor #11197 gives Lite). `server_start` is optional: an ISO 8601 time that is not after the end of the window, else the replay refuses the night. A server the night does not hold has no recording. |
| The change reads | `get_server_config_changes` answers the recorded change, with `previous_capture_time`. `get_database_config_changes` and `get_trace_flag_changes` answer `empty`: the night records one change. |
| The samples | `get_wait_stats` (the three top waits, no more), `get_wait_trend` for each of them (15-minute buckets, 192 points) and `get_query_store_duration_trend` (hourly), each over the run window, so the baseline, current and confirm windows are cut from one answer. The collection logs and schedules are those of `server_config` (hourly), `wait_stats` (every 15 minutes) and `query_store` (hourly), with no gap. |

**The rules of agreement.** At start the replay refuses a change night whose recordings do not agree with each other, with `night <name> does not agree with itself: <what>`. The rules are `CHANGE_RULES` in `lite_replay.py`, one function each. `change.json` holds the `server`, the `setting` and the `change_time` that the recordings must agree with.

| Rule | The night is refused when |
|---|---|
| `one_server` | `list_servers` does not list the one server of `change.json`, or a recording is keyed by another server. |
| `one_change` | `get_server_config_changes` does not hold exactly one change, with the setting and the time of `change.json`, a `value_in_use` that changed, a `previous_capture_time` before it by 2 hours at most, and a `change_time` inside the run window. |
| `capture_times` | the `server_config` collection log lacks a run at `previous_capture_time` or at `change_time`, holds a run between them, or the schedule of the collector is not the length of that gap. |
| `wait_types` | the wait types of `get_wait_stats` and the wait types that have a `get_wait_trend` recording are not the same, or a trend names another wait type than its key. |
| `wait_totals` | a wait type's trend (rate times bucket length, over every point) does not sum to its total in `get_wait_stats`. |
| `points_in_window` | a point of a wait trend or of the Query Store series is outside the run window with its whole span, or the points are not one span apart (a hole or an overlap). |

A `change.json` that is not an object with a `server`, a `setting` and a `change_time`, and a change night with no recording of one of the reads above, `list_servers`, the collection log or the schedules, is refused with its own message. The windows, the state of the change (`ready`, `too_recent`) and the other nights of #147 are not part of this night: it holds the one change that is `ready`.

## What it does not do

- The Lite replay runs no model. The investigation step and the query-variants step need the Claude CLI login of the seat, unless the seat turns on the recorded answers of "Recorded model answers", which are written by hand and are not a model's judgment.
- It runs no SQL Server. The run ledger of the morning check needs one too, so a computer with no SQL Server stops at "Ledger start failed" with the replay as the Lite. For a first run with none, start the step runner with `engines/step-runner/steps-no-server.json` (see "First run" in `engines/n8n/README.md`), which stubs the ledger and the fix test. The stub of the fix test runs no query: it answers that the steps file has no fix test, so a report from that file says no fix test ran a variant. The fix test leg, with a real fix test, needs the SQL Server container of the seat, with the copy that `components/fix-test/settings.example.json` describes. The `copy_of` setting must be `StackOverflow2013`, the database of the regression.
- It does not hide a full-width copy of the token in a tool result or in the reason of an error: the hide of the token matches the letters of the token in any letter case, and a full-width letter is a different character. The same holds for the forms that read as letters of the token under NFKC or a full case fold and that are not letter case: the ligatures U+FB06 for st and U+FB01 for fi (NFKC folds them), and U+00DF for ss (NFKC leaves it as it is, and a full case fold reads it as ss).
- It shows no error of Lite that nests more than 50 levels of lists and objects. The reason reads "Lite refused the call: the error nests more than 50 levels, so it is not shown", with no part of the error in it.
- It has no record mode. The night is written by hand, and it is not a copy of any real run.
- It does not change with the clock. It checks the window of a call against the night, and nothing else about whether a request makes sense.

## Test

```
python3 -B -m unittest discover -s engines/lite-replay/tests
```

`tests/test_investigation_state.py` holds the cases of the incident night: the list, the claim twice, the submit twice with the file of the first arguments, the state of one process and of a shared state file, the reads of the night, the refusal of a night that disagrees with itself, the unchanged tools of `lab-night-1`, and a plant for each rule of the state.

`tests/test_change_night.py` holds the cases of the change night: its `tools/list` (the one of `tools.json`), each recording answered, the wait type key and the `empty` answer, the samples read through `components/change-samples` and `change-significance`, the refusal of a night that disagrees with itself (a case for each rule, and for each decision line of them, #188), the edges of the rules that must start (a gap of exactly two hours, a change at the start and at the end of the window, a total 1 ms off, a point with a rate of 0 and one with none), the standard night answering by wait type, and a plant for each rule and for the wait type key.

`tests/test_call_arguments.py` holds the cases of the arguments of a call (#197): `server_name` is optional on every tool where Lite's is (the one enabled server is the default, several or none is Lite's `invalid`, and `get_collector_schedules` only filters by it), `hours_back` of `get_wait_trend` is checked against Lite's 1 to 168 before the width, `bucket_minutes` in digits in text is read as a number, and `get_query_store_duration_trend` takes Lite's `server_name`, `hours_back`, `as_of` and `database_name`, refuses a `query_id` as an unknown argument and answers a call with no `query_id`. `get_query_duration_trend` does the same with Lite's `bucket_minutes` as well (#204). An unknown argument is refused in the words of Lite's `McpUnknownArgumentGuard`: the near miss of the key (`Did you mean 'hours' -> 'hours_back'?`), the note that names must match in letter case, then the accepted parameters. `tests/test_wait_trend.py` holds the cases of `get_wait_trend` on every night (#185): a call that leaves out `wait_type` is Lite's `Missing required argument` answer with `isError` true, a wait type the night lacks is `empty` in Lite's words, a call with no `server_name` takes the one server of the night or is refused (#188), the points of each wait type sum to its `get_wait_stats` total, and `bucket_minutes` is honoured as Lite honours it (the width chosen for the window, the allowed range and cap, a valid width the night does not hold). Each rule has a plant that its case must catch.

The tests start the replay on port 0, check the protocol, run the Lite read of `read_collection_log.py`, `lite_to_gate`, the gate and `build_findings` against it, and plant a defect for each rule. `tests/test_replay_claude.py` runs `claude_cli.py` with `replay_claude.py` as its CLI for both findings and for the variants, then the check-input step, the number check, the variants check and the approval request on those answers. It also plants a wrong number in a recorded answer, and a defect for each rule of the recorded CLI. No test calls a model or a SQL Server.

## Recorded model answers

The two model steps, `investigation-step` and `query-variants`, call the Claude CLI. `replay_claude.py` is a stand-in for that command, so a seat with no model sign-in runs the whole morning check on the recorded night. It is off by default. Turn it on with two keys of the runner's config, keys that `claude_cli.py` already reads. Put them in a copy of the runner config outside the repository (not in the committed `engines/step-runner/config.json`) and start the runner with `--config <copy>`:

```json
{
  "claude_command": ["C:/path/to/python.exe", "C:/path/to/agent-workflows-lab/engines/lite-replay/replay_claude.py"],
  "model": "replay"
}
```

Give the full path of the script and the full path of Python too (`/usr/bin/python3` on Linux and macOS). `claude_cli.py` starts `claude_command` as it is and does not map `python` to the runner's Python, so a box with only `python3` would answer the error `the CLI did not start: FileNotFoundError`. The `model` key is the name that the runner records for the step, so the output of a replayed step says `replay` and does not read as a run of a model. `replay_claude.py` holds the config to it: unless `--model` is `replay`, it answers nothing and ends in an error result that says to set `"model": "replay"`, so a config with `claude_command` set to the replay and `model` left at the committed default fails at once and never logs a replayed answer as a run of that model at cost 0. The token of `lite_token_command` must not be `replay` or any other word of the output, because the runner replaces the token wherever it appears in a step's output, and a token of `replay` would turn the step's `"model": "replay"` and the reason `replay_claude: ...` into `<token>`. The runner starts the CLI in an empty temporary folder, so a path from the repository root would not be found there. Set it with the two keys of "Point an engine at it" (`lite_mcp_url` and `lite_token_command`), because the recorded CLI makes the Lite calls of its answer through the address in the MCP config that the runner gives it, with the token of `LITE_MCP_TOKEN`. Nothing else changes: the runner builds the same command, reads the same stream, and runs the same checks on the answer. To turn the replay off, start the runner without that copy: the committed config has `claude_command` null, so the runner starts the Claude CLI again. If the key is on in a run against Lite itself, the step gives `error`, because Lite has no recorded answer for its findings and no lab server.

The night comes from the environment variable `LITE_REPLAY_NIGHT` of the runner, default `lab-night-1`, because the runner does not pass `--night`. Start the Lite replay with the same night.

**What it does.** It takes the arguments of `claude_cli.py` (an argument that the runner does not give today is refused), reads the prompt on stdin, and finds the answer by the component (the folder of `--system-prompt-file`) and the finding id of the input. For each Lite call that the answer lists, it makes the call for real against the replay and puts the call and its result into the stream as the CLI does. Then it gives the answer through the `StructuredOutput` call and the result event. So `check_tools.py`, the schema check, the echo of the finding, the count of tool calls and `tool_data` run on the recorded answer against real tool data, and so do the steps after it: the number check, the query-variants check and the approval request.

| Component | Finding | Lite calls | Answer |
|---|---|---|---|
| `investigation-step` | `cpu_regression-lab-a` | `get_query_store_regressions`, `get_query_store_duration_trend`, `get_top_queries_by_cpu` | The plan change of query 4021 with its numbers, and a proposed fix. |
| `investigation-step` | `blocking-lab-b` | `get_blocked_process_reports`, `get_blocking_stats`, `get_object_locking` | Session 55 as the head blocker, with the waits. |
| `query-variants` | `cpu_regression-lab-a` | none, the step has no tools | Three variants of the query text of the night: `recompile`, `filter_first` and `one_thread`. |

The approval step makes one request for `lab-a`. The blocking finding is not a CPU regression, so it gets none.

**What the answers are.** They are written by hand for this night. They are test values that agree with the numbers of the night, and they are not a model's output. A run with them proves the wiring and the checks. It does not prove the model's judgment: a model may call other tools, write other words, or fail a check that these answers pass. A replayed run does not test the cost, time or turn limits either: the stand-in ignores `--max-budget-usd` and `--max-turns` and reports a cost of 0.0. The notes of each engine that uses them must say that the model steps were replayed.

**Where they are.** `nights/<night>/model/<component>/<finding id>.json`:

```json
{
  "tool_calls": [{"tool": "get_blocking_stats", "arguments": {"server_name": "lab-b", "hours_back": 12, "as_of": "2026-01-15T06:00:00Z"}}],
  "answer": {"finding_id": "blocking-lab-b", "...": "what the schema.json of the component asks for"},
  "original_sql": "query-variants only: the text of the query that the variants were written for"
}
```

`tool_calls` lists the calls that the answer rests on, in order, and each must be a tool of the allow list of the component. The runner does not count the answer's own `StructuredOutput` call against `max_tool_calls` of a step with tools, so an investigation lists at most 6. A tool that the answer cites as evidence must be one of these calls, and not a tool called only for another server, or the runner makes an `ok` answer `unavailable`. A call that gave an error result ends the replay in `error`, see "When it cannot answer". A cited call counts as one that worked only when its result comes before the answer call, which the replay always writes. The night folder loader reads only the `.json` files at the top of a night, so this folder does not disturb the tool files.

**When it cannot answer.** It ends in an error result, with exit code 1, that names the component and the finding. The step then says `error`, never `ok` and never an empty answer. These cases do it:

- The finding has no recorded answer, or the file cannot be used.
- A recorded call is not on the allow list of the step.
- Lite gives an error result for a recorded call, for example `no recording of get_blocking_stats for server lab-b in night lab-night-1`. The `tool_result` of that call has `is_error` true in the stream, and no later call is made.
- Lite does not answer a recorded call, answers it with an HTTP error or a redirect, or sends a reply that is not JSON. The `tool_result` says `the call did not get an answer: <class name>`, for example `HTTPError` for a redirect, with no token and no target address in it. The replay follows no redirect and uses no proxy of the environment, so the token goes only to the address of `--mcp-config` (#635). A JSON-RPC error of Lite keeps its text, with the token written as `[hidden]` if the text quotes it.
- The `original_sql` of a query-variants input is not the text that the answer was written for. A change of the query in the night needs a new answer.

Since PR 232 the message of the step holds the reason: `the agent run failed: error_during_execution: <the reason>`, cut so that the whole message is at most 300 characters. A reason longer than that is cut in the message, and the recorded CLI run by hand with the input of the step on stdin shows it whole (this form shows a missing answer, and a call needs the MCP config of the runner). A Windows box writes `python` where the command says `python3`:

```
python3 engines/lite-replay/replay_claude.py -p --model replay --output-format stream-json --mcp-config "{}" --system-prompt-file components/investigation-step/prompt.md < input.json
```

The last line is the result event, and its `errors` list holds the reason, as the real CLI writes an `error_*` result (there is no `result` key).
