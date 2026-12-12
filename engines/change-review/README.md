# change-review

The host steps of the change review flow (#147, part 5a, #191). They are fixed steps that the step runner runs like the steps of `engines/morning-check` and `engines/oncall`: one JSON object in, one JSON object out, exit code 0 when `continue` is true and 1 otherwise. The agent never calls them. The offline flow test (`tests/test_change_review_flow.py`, played by `tests/flow_driver.py` with a stand-in for the run ledger) and `tests/parity.json` are here.

`tests/flow_driver.py` runs the flow as a workflow file runs it (#147 part 9a). Its table `FLOW` has the shape of a workflow file, and the driver runs it with the rules of `engines/langgraph/interpreter.py`. Its rows in `tests/parity.json` are the rows that `workflows/change-review.json` must give.

`workflows/change-review.json` is `FLOW` with the trigger, an hourly schedule and a manual start (#147 part 9b). `TheFlowTable` in `tests/test_change_review_flow.py` checks that the two are the same and that the checker takes the file. `engines/langgraph/tests/test_change_review_file.py` runs the file through the LangGraph interpreter against every row.

The rows of `tests/parity.json` are the one reference for every engine: the LangGraph interpreter, the n8n export generated from the file and the Windmill flow each run all of them (`engines/langgraph/tests/test_change_review_file.py`, `engines/n8n/tests/test_generated_change_review_parity.py` and `engines/windmill/tests/test_change_review_rows.py`). Besides the nights, the rows hold the refusals of the run ledger (#147): a start_run that is down or answers `already_succeeded` at each of the three places it can fall, a begin_step, finish_step or finish_run that is down, a finish_run that answers an error, a claim that another run holds, a run window that is not a time, and a run report with no output. A `Case` of `tests/flow_driver.py` sets such a ledger up with its `ledger` function, on the driver's `LedgerStub`, so the same case runs on any engine. Regenerate the file with `python engines/change-review/tests/flow_driver.py --print > engines/change-review/tests/parity.json`.

| Step (`steps.json`) | File | What it does |
|---|---|---|
| `change-review-run-window` | `cr_run_window.py` | `window_end?` becomes `as_of` (the run time to the second when it is absent), `window_hours` 48, and the ledger run key `<engine>:<execution_id>`. |
| `change-review-read-changes` | `cr_read_changes.py` | Per server: the three change reads, the whole `server_config` collection log and its schedule. Gives `answers`, `collection_logs` and `schedules`. The gate watches `server_config` only. Lite's stock schedule collects `database_config` and `trace_flags` with frequency 0, on load only (`CollectorScheduleDefaults.cs` of Lite), and `lite_to_gate` refuses a collector whose frequency is not above 0, so the gate cannot watch them. An empty answer for a database configuration or trace flag change is no proof that nothing changed. |
| `change-review-read-samples` | `cr_read_samples.py` | Per ready set: `get_wait_stats` (limit 10, so a tie at the cut of 3 is decided by name in `change-samples`), `get_wait_trend` for the top wait types, `get_query_store_duration_trend`, `get_server_properties` for `server_start`, and the logs and schedules of the two gates. A call that failed while the set is ready stops the set with `read_failed`: no model call and no note. The claim stays begun, and the next hourly run takes it over, because the stale limit (1800 s) is shorter than an hour. A note would finish the ledger step, and every later run would answer `already_noted`. The step does not guess when the next run comes. The first run that finds the set past its ready band (`too_old`) writes the final note, `could not check`, on the path of any set that is not ready, whatever the gap between runs. A failed call is any read of Lite that raised or did not answer with an object, and any collection log read that ended with status `error` or `unavailable` (a call that raised, a refusal of Lite, or a log that could not be read whole). A word that Lite answered (`empty`, `not_collected`, `precondition`) is not a failed call. A failed `get_server_properties` does not stop the set: the verdict then judges a restart from the rows alone. A gate that failed on the log of a window that is over is not retried, because a later run reads the same log. A collection log that Lite refused on its first page (the status word `invalid`, with `hints.parameter`: Lite's tool guide says "retrying unchanged answers the same way") is not retried either: the run sends the same request every hour, so the set goes on, the gate says it could not check, and the note is written at once. The rest of the failed logs (`error`, `unavailable`, a log that could not be read whole) keep the retry, because Lite marks none of them as permanent: a log that hits the page cap (`max_log_pages`) or makes no progress looks the same as a log that a busy hour cut, so such a set waits up to 12 hourly runs (the ready band of 12 hours 15 minutes to 24 hours) for the `too_old` note, and no retry counter decides it earlier. |
| `change-review-plan` | `cr_plan.py` | After the server loop, from the server list and the loop's records: the flat list of sets to work (each `{server, set}`), the word of each server, the skipped rows, the `too_recent` sets, the words of the run so far (`outcomes`), and whether the run needs a ledger row. It is `ledger.start_after`. |
| `change-review-ready` | `cr_ready.py` | Per set: `continue` true when the set's state is `ready` and its `source` is `server_config` (or the set gives no source). Every other state, and a ready set of any other source, answers ok, false, `not_ready`. |
| `change-review-gates` | `cr_gates.py` | Per ready set: the two gates of step 8 from the `gate_entries` of read-samples, each `morning-check-lite-to-gate` and then the gate, in one step. Answers `gates` `{baseline, current_confirm}`, each `{status, continue}`. `continue` is true only when both gates continue. |
| `change-review-significance` | `cr_significance.py` | Runs `change-significance` once per metric. Always `ok` with `continue` true. A crash or timeout of one check is `undecided` for that metric. There is no `steps.json` entry for `change-significance` itself. |
| `change-review-claim` | `cr_claim.py` | Runs `begin_step` for one set (`ledger_run_key`, effect key `change-review:<change_key>`, 1800 s, take over) and answers `decision` and `attempts`: ok with `continue` true for `go`; ok, false, `held` for `in_progress`; ok, false, `already_reviewed` for `already_done`; error, false, `ledger_failed` for anything else. When both of the note's files, the `.md` and the `.json`, are there it answers ok, false, `already_noted` instead (a lone `.md` or a lone `.json` is what a stopped write leaves, and counts as no note) (finishing the claim at once after a `go`), so no model call follows. |
| `change-review-write-note` | `cr_write_note.py` | Writes `reports/change-review/<server>/<change_key>.md` and `.json` as a pair: both temporary names are written before either `os.replace`, and a `.json` that fails after the `.md` was placed removes that `.md`. A pair that is there is never replaced. The server folder is the name written as %XX for each character that is not a letter, digit, dot, dash or underscore, and a name that makes more than 100 characters is cut at an escape and ends in `~` and 16 hex digits of the SHA-256 of the name, so a long name is still a folder that Windows accepts. A lone surrogate in the text of the `.md` is written as its `\uXXXX` escape, as the `.json` writes it, and a text that cannot be encoded is `write_failed`. A call that finds exactly one final file removes it first and then writes the pair again, and a removal that fails is `write_failed` with nothing placed. A write that fails after the lone file was removed is `write_failed` too, and its reasons say that the lone file is gone and not put back. |
| `change-review-write-run-report` | `cr_write_run_report.py` | Writes `reports/change-review-runs/<run_key>.md` and `.json` through temporary names and `os.replace`. It lists the skipped rows, which no note holds. It takes two forms. The old form is `{run_key, as_of, outcome, servers, sets, skipped}`. The plan form is `{run_key, as_of, plan, sets}`: the whole answer of `change-review-plan` and the records of the set loop. The plan form also answers `outcomes`, the words of the run. A body with keys of both forms is `bad_input`. |

`cr_ledger.py` holds the ledger decisions as pure functions (no call), and `config.json` the settings. Both folders under `reports/` are in `.gitignore`.

## `server_start` and a Lite that does not give it

`server_start` is `sqlserver_start_time` of `get_server_properties`, as a UTC time with `Z`. Lite's tool does not give it today, so it is null. Null is not a restart (CR12): `change-verdict` then judges a restart from the rows alone (a setting that is not dynamic, or one that says it needs a restart), and `change-note` says the start time was not read. A call that failed, a status word, a missing or unreadable value are all null, with the reason in `reasons`.

## Ends (#147 section 2)

A step's `status` is one of the runner's six words. A stop has one `outcome`. A step that goes on has none.

| Step and answer | status | continue | outcome |
|---|---|---|---|
| run-window: built | ok | true | |
| run-window: a field is not valid, or `window_end` is in the future | precondition | false | bad_input |
| read-changes: every call answered | ok | true | |
| read-changes: a call failed (its envelope is `{status: error}` in the answer it belongs to) | unavailable | true | |
| read-changes: the client of Lite could not start | error | false | changes_not_watched |
| read-changes: bad input | precondition | false | bad_input |
| read-samples: every call answered | ok | true | |
| read-samples: a call failed (the set is ready, so a later run reads it again or finds it too_old and notes it) | unavailable | false | read_failed |
| read-samples: the client of Lite could not start | error | false | step_failed |
| read-samples: bad input (windows, hours, `as_of`) | precondition | false | bad_input |
| plan: the run needs a ledger row | ok | true | |
| plan: an empty server list | ok | false | no_server |
| plan: no server needs a row, and no set is worked | ok | false | the last server word (no_change or too_recent) |
| plan: bad input | precondition | false | bad_input |
| ready: the set is ready and its source is `server_config` (or it gives none) | ok | true | |
| ready: any other state, or a ready set of any other source | ok | false | not_ready |
| ready: bad input | precondition | false | bad_input |
| gates: both gates continue | ok | true | |
| gates: a gate did not continue, or had no gate input | ok | false | gate_failed |
| gates: bad input | precondition | false | bad_input |
| significance: any checks, a crash and a timeout included | ok | true | |
| significance: bad input | precondition | false | bad_input |
| write-note: files placed | ok | true | noted |
| write-note: both files already there | ok | true | already_noted |
| write-note: a file could not be written or moved, and no final file of the call remains | error | false | write_failed |
| write-note: the `.md` that the call placed could not be removed after the `.json` failed | error | false | write_left_file |
| write-note: bad input | precondition | false | bad_input |
| write-run-report: files written | ok | true | |
| write-run-report: a file could not be written | error | false | write_failed |
| write-run-report: bad input, or a body with keys of both forms | precondition | false | bad_input |

The words of #147 section 2 that no host step says are said by the components or the ledger: `changes_not_watched` for a change read or the `server_config` gate that did not pass (`change-candidates`, the gate), `no_change`, `too_recent`, `no_server` (the list of servers), and `noted` for a `too_old` or `cannot_place` set. `cr_ledger.py` gives `already_succeeded` (`start_run`), `already_reviewed` and `held` (`begin_step`) and `ledger_failed`.

## The ledger (#147 section 6)

Workflow `change-review`, run key `ledger_run_key`. This is the order of the flow (CR2 to CR4 on #147, and part 9a):

1. `change-review-run-window`. A stop here ends the run with no run report and no ledger call (`on_false: end`). There is no run key yet.
2. The server list. Then, for each server, the change reads, the gate of the `server_config` log and `change-candidates`. A stop ends that server only.
3. `change-review-plan`. It is `ledger.start_after`, so `start_run` comes right after it, and only when the plan goes on.
4. `start_run`, once per run. `already_succeeded` ends the run there, with no run report and no `finish_run`. A refused `start_run` ends the run `ledger_failed`, with no run report.
5. For each set of the plan: `change-review-claim`, `change-review-ready`, the sample reads, the two gates, `change-samples`, the significance checks, `change-verdict`, the agent steps, `change-note` and `change-review-write-note`. A stop ends that set only.
6. The run report, then `finish_run` with `{stop, report}`.

The plan decides whether the run needs a ledger row (CR2). It goes on for a set that is not `too_recent`. It also goes on for a server that stops with `changes_not_watched` (CR2b on #147: a window that was cut or began late, a change read whose client could not start, a `server_config` gate with no `gate_input`, or a gate or a read that failed). CR2c on #147 adds every stop with a failure status before the first set: a status that is any word but `ok` or `empty`, or a step that gave no output. That is a read-changes step that answers `bad_input` or ends with no output, a `change-candidates` step that ends with no output, and a server list that failed. Each of these sends `start_run`, and the run ends `failed`. So the ledger holds a failed run for a night that change review could not read. A night with nothing to review is not the same.

A clean hour with nothing to do sends no ledger call. That is an hour with no change, an empty server list (`no_server`), or only `too_recent` sets. The plan then stops with status `ok` and its word. The flow has `ledger.report_before_start` (GW37 on #148), so the run report is still written, with no `start_run` and no `finish_run`. The run has no run status. GW37a covers a stop with status `ok` only. A plan that gives no output or answers another status ends the run with no run report and no ledger call.

For each set, `change-review-claim` runs `begin_step` (effect key `change-review:<change_key>`, step name `change-review-note`, stale after 1800 s, take over) and answers `decision` and `attempts`. `change-review-write-note` ends the claim itself with `finish_step`. It takes `ledger_run_key` and `attempts` of the claim's answer, as the report writer does. No engine calls the ledger between the two steps, and an engine carries one number for a set, `attempts`.

`finish_run` sends `stop` and `report`, as a file's flow does. `stop` is the run's stop, or null. `report` is the whole answer of the run report. The ledger step picks the word with `ledger_step.pick_run_status`. For change review with no `outcomes`, the row `report_outcomes` reads the `outcomes` list of the report's output.

The claim step looks for `reports/change-review/<server>/<change_key>.md` and `.json` once `begin_step` has answered (CR4). A `change_key` or run key that is not valid is refused as `bad_input` before any ledger call. When both files are there and `begin_step` answers `go`, the claim step finishes the claim at once with `finish_step` and answers ok, `continue` false, outcome `already_noted`; when it answers `already_done` there is nothing to finish and the answer is the same. A rerun after a crash between the note write and `finish_step` therefore makes no model call. A note that is there does not turn a failed ledger into `already_noted`: any other decision (`in_progress`, `stale`) or a failed call reads as it does for a set with no note. A second `begin_step` of the same run for the same key answers `in_progress` with the first attempt's number (pinned in `engines/morning-check/tests/test_ledger_step.py`), so the claim answers `held` and the run ends `failed`.

| Answer | Result |
|---|---|
| `start_run` started, restarted, resumed | go on |
| `start_run` already_succeeded (sent after `change-review-plan`, CR2) | ok, false, `already_succeeded`, no `finish_run` |
| `begin_step` go | go on, with `attempts` for the note step |
| `begin_step` already_done / in_progress | ok, false, `already_reviewed` / `held` (the run ends `failed`: the flow never sends `incomplete`, which the ledger refuses while this run holds the claim, CR6a on #147) |
| any other ledger answer, a failed call, an answer that is not an object with status ok | error, false, `ledger_failed` |
| write-note `noted` or `already_noted` (the step sends it itself when it got `ledger_run_key` and `attempts`, both or neither, and a run key and an `attempts` of 1 to 1000000 that `finish_step` accepts: otherwise the call is `bad_input`, writes nothing and sends no `finish_step`, so the claim stays started for the reaper) | `finish_step` finished |
| write-note `write_failed` (known to have left no final file of the call and none of its temporary files: the pair is placed together or not at all. A lone file that the call removed first stays removed, and a reason line says so) | `finish_step` failed |
| write-note `write_left_file` (the `.md` that this call placed could not be removed after the `.json` failed) | no `finish_step`: the claim stays started until the stale limit. The `.md` is then a lone file (the old `.json` of a lone state was removed before the write), so the next run writes the pair again and no person is needed (CR6a on #147, M1 of the review of PR 308) |
| a step that gave no output, a crash, a timeout or any other answer | no `finish_step`: the key stays begun for the reaper |
| a `finish_step` that was not answered ok | `ledger_failed`, then `finish_run` `failed` (#193). The step key stays started for the reaper: error 50022 refuses only `succeeded` and `incomplete` while a step is begun |
| a `finish_run` that was not answered ok | `ledger_failed` with no run status recorded: the flow's outcome is `ledger_failed` and its run status stays empty, never the word that was sent (`after_finish_run`, #191). The run report is written before `finish_run`, so it holds the servers and sets of the run (and the outcome of a stop), not this refusal |
| `begin_step` already_done, final note files missing | `change-review-write-note` with `already_done` true makes no final file from any `.tmp` file, moves, removes and makes no `.tmp` file, and answers ok, `already_noted`, with a reason line for each final file that is not there (as on-call `already_reported`, #193) |

The run report's `outcomes` are the plan's words, then the word of each worked set, then `too_recent` for each set that waits. The word of a set is the claim's outcome when the claim did not go on. Else it is the note step's outcome, or `step_failed` when the note step did not run or gave no output. A set that the sample reads stopped for a later run has `read_failed`, and its item in the report's `sets` carries its `change_time`. A run that comes after the set has left its 48 hour read (the last ready run was within the band, and the next run is more than 24 hours later) never sees the set, so its run report names the hours from the set's `change_time` to the start of its own window in `unread` and in the line "No run read N minutes": the first run that cannot find the set names it, and no later run repeats it. A `too_recent` set is the same: its item in the report's `sets` carries its `change_time`, and a run that comes 36 to 48 hours after the run that listed it (the set is then older than the 48 hour read) names the hours once, unless a later report finished the set. A set ends with the `could not check` note, or with that line, whatever the gap between runs. The words are the ones of #147 section 2. `ledger_step.CLEAN_OUTCOMES["change-review"]` is `noted`, `already_noted`, `already_reviewed`, `too_recent` and `no_change`: every outcome clean ends the run `succeeded`. `ledger_step.INCOMPLETE_OUTCOMES["change-review"]` is empty: this flow never ends `incomplete`, because the ledger refuses `incomplete` (50022) while the run's own claim is started, which a retry with the same run key meets as `in_progress`. `held` is therefore a word of no clean table and ends the run `failed`, as do any failure word (`changes_not_watched`, `ledger_failed`, `write_failed`, `write_left_file`, `bad_input`, `step_failed`, `read_failed`), an empty list and a word of no table.

The two ends of a run read the same list in different ways:

- The run status that goes to the ledger reads every word, and the order does not matter. It is `succeeded` when each word is clean, and `failed` otherwise.
- The run's outcome is the last word of `outcomes`, in the order above. It is not a rank. Two sets with the words `noted` then `held` end `held`, and the same words the other way round end `noted`. That run's status is `failed` in both orders, because `held` is not clean. A noted set and a waiting set end `too_recent`, because the waiting sets come last. In the row with three servers, the outcome is `noted`, the word of the one set, because the sets come after every server word.
- When the report gave no `outcomes`, or an empty list, the run has the outcome of its stop. A run with no server ends `no_server`, the plan's outcome. A plan step that crashes writes no report, so the run ends with the outcome of that stop, which is null.
- The plan picks its own outcome the same way: the last word of its `outcomes`, or `no_server` for an empty list.

The rows of `tests/parity.json` hold this rule. The engine tests of the file read a run's outcome with the same rule.

## File shape (#147 part 9a)

A workflow file has no expressions. Each body is a path or a plain constant per key, one level deep. A path that gives nothing leaves its key out, and the step reads an absent key as null. A loop gives a list of records. Each record is `{<as>: the item, <each inner id>: the answer of that step, or null when it did not run}`. The answer is the runner's whole answer, with `exit_code` and `output`.

Two host steps read the records by these ids, so a file must use them:

- `change-review-plan` gets `{listed, servers}`. `listed` is the answer of the server list. `servers` is the server loop with `as` `srv` and the inner ids `changes`, `to_gate`, `gate` and `candidates`.
- The run report gets `{run_key, as_of, plan, sets}`. `plan` is the plan's answer. `sets` is the set loop over `plan.output.sets` with `as` `set`. It reads the inner ids `claim` and `write_note`. Each item of the set loop is `{server, set}`, so a path reads `set.server` and `set.set.<field>`.

The plan answers each set as `{server, set}` with the set of `change-candidates` as it is, because `change-verdict` and `change-note` refuse a set with any other key.

## The agent steps and the bodies a workflow file can build (#147 part 10c)

For a verdict whose `continue` is true, steps 12 and 13 run `investigation-step`, `morning-check-check-input` and `number-check`, and `change-note` follows. A workflow file has no expressions, so each body is a path or a plain constant per key, one level deep. The reference driver sends these bodies:

- `morning-check-check-input` gets `{"finding": <change-verdict check_finding>, "investigation": <the output of investigation-step>}`. `check_finding` is the record `{server, data, investigate}` that `change-verdict` answers beside `finding` and `page`, so the file passes one path to it. It is null exactly when there is no `finding`.
- `change-note` gets `server`, `as_of`, `set`, `gates` and `verdict` as before, and `investigation` and `number_check`: the outputs of `investigation-step` and `number-check` as they are, each null when the step did not run. `change-note` holds the rules that the driver held in code before: no agent when `investigation` is null or its write-up has no summary, `proposed_fix` from the write-up's `fix.what` (null when there is none), and the explanation kept only when the investigation's status is `ok` and the number check passed. For any other status the note says the explanation was not kept and names the parts the step could not read.

So an engine passes one path to `check-input` for its `finding` and two paths to `change-note` for the agent steps.

## Test

`python -B engines/change-review/tests/test_cr_<step>.py` for `run_window`, `read_changes`, `read_samples`, `plan`, `ready`, `gates`, `significance`, `claim`, `write_note`, `write_run_report` and `ledger`, and `python -B engines/change-review/tests/test_change_review_flow.py` for the whole flow against a replayed change night and a stand-in ledger. Each file runs its cases against a fake Lite (no network, no model, no SQL Server), then plants defects one at a time and fails when the case that names a plant does not catch it. `tests/planted_step.py` runs a host step with one rule planted. The step's own test and the flow test both plant it.

Reprint the fixture after a change of the flow: `python engines/change-review/tests/flow_driver.py --print > engines/change-review/tests/parity.json`.
