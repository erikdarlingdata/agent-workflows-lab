# change-review

The host steps of the change review flow (#147, part 5a, #191). They are fixed steps that the step runner runs like the steps of `engines/morning-check` and `engines/oncall`: one JSON object in, one JSON object out, exit code 0 when `continue` is true and 1 otherwise. The agent never calls them. The wiring of each engine, the change night's start time, the offline flow test and `tests/parity.json` are part 5b.

| Step (`steps.json`) | File | What it does |
|---|---|---|
| `change-review-run-window` | `cr_run_window.py` | `window_end?` becomes `as_of` (the run time to the second when it is absent), `window_hours` 48, and the ledger run key `<engine>:<execution_id>`. |
| `change-review-read-changes` | `cr_read_changes.py` | Per server: the three change reads, the whole `server_config` collection log and its schedule. Gives `answers`, `collection_logs` and `schedules`. |
| `change-review-read-samples` | `cr_read_samples.py` | Per ready set: `get_wait_stats` (limit 10, so a tie at the cut of 3 is decided by name in `change-samples`), `get_wait_trend` for the top wait types, `get_query_store_duration_trend`, `get_server_properties` for `server_start`, and the logs and schedules of the two gates. |
| `change-review-significance` | `cr_significance.py` | Runs `change-significance` once per metric. Always `ok` with `continue` true. A crash or timeout of one check is `undecided` for that metric. There is no `steps.json` entry for `change-significance` itself. |
| `change-review-write-note` | `cr_write_note.py` | Writes `reports/change-review/<server>/<change_key>.md` and `.json` through temporary names and `os.replace`. A final file is never replaced. |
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
| write-note: a file could not be written | error | false | write_failed |
| write-note: bad input | precondition | false | bad_input |
| write-run-report: files written | ok | true | |
| write-run-report: a file could not be written | error | false | write_failed |
| write-run-report: bad input | precondition | false | bad_input |

The words of #147 section 2 that no host step says are said by the components or the ledger: `changes_not_watched` for a change read or the `server_config` gate that did not pass (`change-candidates`, the gate), `no_change`, `too_recent`, `no_server` (the list of servers), and `noted` for a `too_old` or `cannot_place` set. `cr_ledger.py` gives `already_succeeded` (`start_run`), `already_reviewed` and `held` (`begin_step`) and `ledger_failed`.

## The ledger (#147 section 6)

Workflow `change-review`, run key `ledger_run_key`. `start_run` once per run, `begin_step` per set that is not `too_recent` (effect key `change-review:<change_key>`, stale after 1800 s, take over), `finish_step` after the note step, `finish_run` at the end by `ledger_step.pick_run_status`.

| Answer | Result |
|---|---|
| `start_run` started, restarted, resumed | go on |
| `start_run` already_succeeded | ok, false, `already_succeeded`, no `finish_run` |
| `begin_step` go | go on |
| `begin_step` already_done / in_progress | ok, false, `already_reviewed` / `held` (the run ends `incomplete`) |
| any other ledger answer, a failed call, an answer that is not an object with status ok | error, false, `ledger_failed` |
| write-note `noted` or `already_noted` | `finish_step` finished |
| write-note `write_failed` or `bad_input` (known to have left no complete note and none of its temporary files: after `write_failed` one final file may be there, and a rerun places the other) | `finish_step` failed |
| a step that gave no output, a crash, a timeout or any other answer | no `finish_step`: the key stays begun for the reaper |
| a `finish_step` that was not answered ok | `ledger_failed`, then `finish_run` `failed` (#193). The step key stays started for the reaper: error 50022 refuses only `succeeded` and `incomplete` while a step is begun |
| a `finish_run` that was not answered ok | `ledger_failed` with no run status recorded: the flow's outcome is `ledger_failed` and its run status stays empty, never the word that was sent (`after_finish_run`, #191). The run report is written before `finish_run`, so it holds the outcome of the run, not this refusal |
| `begin_step` already_done, final note files missing | `change-review-write-note` with `already_done` true makes no final file from any `.tmp` file, moves, removes and makes no `.tmp` file, and answers ok, `already_noted`, with a reason line for each final file that is not there (as on-call `already_reported`, #193) |

For `finish_run` the outcomes of the sets go to `ledger_step.pick_run_status` as they are, with the words of #147 section 2. `ledger_step.CLEAN_OUTCOMES["change-review"]` is `noted`, `already_noted`, `already_reviewed`, `too_recent` and `no_change`: every outcome clean ends the run `succeeded`. `ledger_step.INCOMPLETE_OUTCOMES["change-review"]` is `held` (a stop because another run holds the set, as `claim_refused` is for on-call): a run with a `held` set and no failure ends `incomplete`. Any failure word (`changes_not_watched`, `ledger_failed`, `write_failed`, `bad_input`, `step_failed`), an empty list and a word of no table end it `failed`, and a failure beats `held`.

## Test

`python -B engines/change-review/tests/test_cr_<step>.py` for `run_window`, `read_changes`, `read_samples`, `significance`, `write_note`, `write_run_report` and `ledger`. Each file runs its cases against a fake Lite (no network, no model, no SQL Server), then plants defects one at a time and fails when the case that names a plant does not catch it.
