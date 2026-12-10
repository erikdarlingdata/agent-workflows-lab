# change-review

The host steps of the change review flow (#147, part 5a, #191). They are fixed steps that the step runner runs like the steps of `engines/morning-check` and `engines/oncall`: one JSON object in, one JSON object out, exit code 0 when `continue` is true and 1 otherwise. The agent never calls them. The offline flow test (`tests/test_change_review_flow.py`, played by `tests/flow_driver.py` with a stand-in for the run ledger) and `tests/parity.json` are here. LangGraph wires them in `engines/langgraph/change_review.py` (#147 part 7), in the order of the driver, and `engines/langgraph/tests/test_change_review_parity.py` compares its run of each case with `tests/parity.json`; no other engine wires them yet.

| Step (`steps.json`) | File | What it does |
|---|---|---|
| `change-review-run-window` | `cr_run_window.py` | `window_end?` becomes `as_of` (the run time to the second when it is absent), `window_hours` 48, and the ledger run key `<engine>:<execution_id>`. |
| `change-review-read-changes` | `cr_read_changes.py` | Per server: the three change reads, the whole `server_config` collection log and its schedule. Gives `answers`, `collection_logs` and `schedules`. |
| `change-review-read-samples` | `cr_read_samples.py` | Per ready set: `get_wait_stats` (limit 10, so a tie at the cut of 3 is decided by name in `change-samples`), `get_wait_trend` for the top wait types, `get_query_store_duration_trend`, `get_server_properties` for `server_start`, and the logs and schedules of the two gates. |
| `change-review-significance` | `cr_significance.py` | Runs `change-significance` once per metric. Always `ok` with `continue` true. A crash or timeout of one check is `undecided` for that metric. There is no `steps.json` entry for `change-significance` itself. |
| `change-review-claim` | `cr_claim.py` | Runs `begin_step` for one set (`ledger_run_key`, effect key `change-review:<change_key>`, 1800 s, take over) and answers `decision` and `attempts`: ok with `continue` true for `go`; ok, false, `held` for `in_progress`; ok, false, `already_reviewed` for `already_done`; error, false, `ledger_failed` for anything else. When the note's `.json` is there it answers ok, false, `already_noted` instead (finishing the claim at once after a `go`), so no model call follows. |
| `change-review-write-note` | `cr_write_note.py` | Writes `reports/change-review/<server>/<change_key>.md` and `.json` as a pair: both temporary names are written before either `os.replace`, and a `.json` that fails after the `.md` was placed removes that `.md`. A final file is never replaced, and a call that finds exactly one final file writes neither. |
| `change-review-write-run-report` | `cr_write_run_report.py` | Writes `reports/change-review-runs/<run_key>.md` and `.json` through temporary names and `os.replace`. It lists the skipped rows, which no note holds. |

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
| read-samples: a call failed | unavailable | true | |
| read-samples: the client of Lite could not start | error | false | step_failed |
| read-samples: bad input (windows, hours, `as_of`) | precondition | false | bad_input |
| significance: any checks, a crash and a timeout included | ok | true | |
| significance: bad input | precondition | false | bad_input |
| write-note: files placed | ok | true | noted |
| write-note: both files already there | ok | true | already_noted |
| write-note: a file could not be written or moved, and no final file of the call remains; or exactly one final file was found and nothing was written | error | false | write_failed |
| write-note: the `.md` that the call placed could not be removed after the `.json` failed | error | false | write_left_file |
| write-note: bad input | precondition | false | bad_input |
| write-run-report: files written | ok | true | |
| write-run-report: a file could not be written | error | false | write_failed |
| write-run-report: bad input | precondition | false | bad_input |

The words of #147 section 2 that no host step says are said by the components or the ledger: `changes_not_watched` for a change read or the `server_config` gate that did not pass (`change-candidates`, the gate), `no_change`, `too_recent`, `no_server` (the list of servers), and `noted` for a `too_old` or `cannot_place` set. `cr_ledger.py` gives `already_succeeded` (`start_run`), `already_reviewed` and `held` (`begin_step`) and `ledger_failed`.

## The ledger (#147 section 6)

Workflow `change-review`, run key `ledger_run_key`. The order of the engine (CR2 to CR4 on #147): `change-review-run-window`, the server list, for each server the change reads, the gate of the `server_config` log and `change-candidates`. `start_run` comes after `change-candidates`, once per run, and only when at least one set is not `too_recent` or a server stops with `changes_not_watched` (CR2b on #147: a window that was cut or began late, a change read whose client could not start, a `server_config` gate with no `gate_input`, or a gate or a read that failed). A stop that is not watched sends `start_run` and then `finish_run` `failed`, so the ledger holds a failed run for a night that was not watched. CR2c on #147 extends that to every stop with a failure status before the first set: a stop whose status is any word but `ok` or `empty` (a word that no step says, and a step that gave no output, included) sends `start_run` and then `finish_run` `failed` the same way. That is a `change-review-read-changes` step that answers `bad_input` or ends with no output, a `change-candidates` step that ends with no output, and a server list that failed (the list step answers `error`, `unavailable` or another failure word). A night on which change review could not read its input is therefore not the same in the ledger as a night with nothing to review. `change-review-run-window` runs before there is a run key, a start time or a `started_by`, so a stop there still sends nothing. A clean stop with nothing to do writes no ledger row and no `finish_run`: an hour with no change, an empty server list (`no_server`), or only `too_recent` sets (the run report is still written, and the run has no run status). Then for each set that is not `too_recent`, the host step `change-review-claim` runs `begin_step` (effect key `change-review:<change_key>`, step name `change-review-note`, stale after 1800 s, take over) and answers `decision` and `attempts`. The sample reads, the checks, the verdict and `change-note` follow, and `change-review-write-note` ends the claim itself with `finish_step` (it takes `ledger_run_key` and `attempts` of the claim's answer), as the report writer does. No engine calls the ledger between the two steps and carries one number for a set, `attempts`. `finish_run` comes at the end by `ledger_step.pick_run_status`.

The claim looks for `reports/change-review/<server>/<change_key>.json` before it claims (CR4). When the file is there and `begin_step` answers `go`, the claim step finishes the claim at once with `finish_step` and answers ok, `continue` false, outcome `already_noted`; when it answers `already_done` there is nothing to finish and the answer is the same. A rerun after a crash between the note write and `finish_step` therefore makes no model call. A note that is there does not turn a failed ledger into `already_noted`: any other decision (`in_progress`, `stale`) or a failed call reads as it does for a set with no note. A second `begin_step` of the same run for the same key answers `in_progress` with the first attempt's number (pinned in `engines/morning-check/tests/test_ledger_step.py`), so the claim answers `held` and the run ends `failed`.

| Answer | Result |
|---|---|
| `start_run` started, restarted, resumed | go on |
| `start_run` already_succeeded (sent after change-candidates, CR2) | ok, false, `already_succeeded`, no `finish_run` |
| `begin_step` go | go on, with `attempts` for the note step |
| `begin_step` already_done / in_progress | ok, false, `already_reviewed` / `held` (the run ends `failed`: the flow never sends `incomplete`, which the ledger refuses while this run holds the claim, CR6a on #147) |
| any other ledger answer, a failed call, an answer that is not an object with status ok | error, false, `ledger_failed` |
| write-note `noted` or `already_noted` (the step sends it itself when it got `ledger_run_key` and `attempts`, both or neither) | `finish_step` finished |
| write-note `write_failed` or `bad_input` (known to have left no final file of the call and none of its temporary files: the pair is placed together or not at all, and a call that finds exactly one final file places nothing) | `finish_step` failed |
| write-note `write_left_file` (the `.md` that this call placed could not be removed after the `.json` failed) | no `finish_step`: the claim stays started for the reaper, and a person removes the `.md` (CR6a on #147) |
| a step that gave no output, a crash, a timeout or any other answer | no `finish_step`: the key stays begun for the reaper |
| a `finish_step` that was not answered ok | `ledger_failed`, then `finish_run` `failed` (#193). The step key stays started for the reaper: error 50022 refuses only `succeeded` and `incomplete` while a step is begun |
| a `finish_run` that was not answered ok | `ledger_failed` with no run status recorded: the flow's outcome is `ledger_failed` and its run status stays empty, never the word that was sent (`after_finish_run`, #191). The run report is written before `finish_run`, so it holds the servers and sets of the run (and the outcome of a stop), not this refusal |
| `begin_step` already_done, final note files missing | `change-review-write-note` with `already_done` true makes no final file from any `.tmp` file, moves, removes and makes no `.tmp` file, and answers ok, `already_noted`, with a reason line for each final file that is not there (as on-call `already_reported`, #193) |

For `finish_run` the outcomes of the sets go to `ledger_step.pick_run_status` as they are, with the words of #147 section 2. `ledger_step.CLEAN_OUTCOMES["change-review"]` is `noted`, `already_noted`, `already_reviewed`, `too_recent` and `no_change`: every outcome clean ends the run `succeeded`. `ledger_step.INCOMPLETE_OUTCOMES["change-review"]` is empty: this flow never ends `incomplete`, because the ledger refuses `incomplete` (50022) while the run's own claim is started, which a retry with the same run key meets as `in_progress`. `held` is therefore a word of no clean table and ends the run `failed`, as do any failure word (`changes_not_watched`, `ledger_failed`, `write_failed`, `write_left_file`, `bad_input`, `step_failed`), an empty list and a word of no table.

## The agent steps and the bodies a workflow file can build (#147 part 10c)

For a verdict whose `continue` is true, steps 12 and 13 run `investigation-step`, `morning-check-check-input` and `number-check`, and `change-note` follows. A workflow file has no expressions, so each body is a path or a plain constant per key, one level deep. The reference driver sends these bodies:

- `morning-check-check-input` gets `{"finding": <change-verdict check_finding>, "investigation": <the output of investigation-step>}`. `check_finding` is the record `{server, data, investigate}` that `change-verdict` answers beside `finding` and `page`, so the file passes one path to it. It is null exactly when there is no `finding`.
- `change-note` gets `server`, `as_of`, `set`, `gates` and `verdict` as before, and `investigation` and `number_check`: the outputs of `investigation-step` and `number-check` as they are, each null when the step did not run. `change-note` holds the rules that the driver held in code before: no agent when `investigation` is null or its write-up has no summary, `proposed_fix` from the write-up's `fix.what` (null when there is none), and the explanation kept only when the investigation's status is `ok` and the number check passed. For any other status the note says the explanation was not kept and names the parts the step could not read.

So an engine passes one path to `check-input` for its `finding` and two paths to `change-note` for the agent steps.

## Test

`python -B engines/change-review/tests/test_cr_<step>.py` for `run_window`, `read_changes`, `read_samples`, `significance`, `write_note`, `write_run_report` and `ledger`, and `python -B engines/change-review/tests/test_change_review_flow.py` for the whole flow against a replayed change night and a stand-in ledger. Each file runs its cases against a fake Lite (no network, no model, no SQL Server), then plants defects one at a time and fails when the case that names a plant does not catch it.
