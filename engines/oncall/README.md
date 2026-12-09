# oncall

The host steps of the on-call flow (#126, part 4, #131). They are fixed steps that the step runner runs like the steps of `engines/morning-check`: one JSON object in, one JSON object out, exit code 0 when `continue` is true and 1 otherwise. The agent never calls them. The order of the flow, its ledger calls and the parity fixture are in `tests/flow_driver.py` and `tests/parity.json` (below). The wiring of each engine is a later part.

| Step (`steps.json`) | File | What it does |
|---|---|---|
| `oncall-claim` | `oncall_claim.py` | Claims one request with `claim_investigation_request`, after `tools/list` shows that Lite serves it. |
| `oncall-window` | `oncall_window.py` | Copies the window end from `brief.composed_at` of the claim, reads `get_collector_schedules` for each collector of the family, and builds the entry that `morning-check-lite-to-gate` reads. |
| `oncall-submit` | `oncall_submit.py` | Sends the `submit` of `investigation-report` to `submit_investigation_report`, after `tools/list` shows that Lite serves it. On `reported` it moves the local copy of this claim to the final files. On `already_reported` it keeps a final file that is there and removes its temporary file, and moves the temporary file to the final name when the final file is not there, so the only local copy of a resent submit is kept. |
| `oncall-write-report` | `oncall_write_report.py` | Writes the local copy of the report under temporary names, `reports/oncall/<request_id>.<claim_id>.md.tmp` and `.json.tmp`, and never touches the final files `<request_id>.md` and `.json`. `oncall-submit` moves the temporary files to the final names when Lite answers `reported`, so the final files hold the report that Lite holds. The folder is in `.gitignore`. |

`config.json`: `families` (the families a run may work), `poll_minutes`, `agent_id` (`lab-oncall` in every recording), `collectors` (the collectors to read, for each family) and `max_brief_bytes` (the cap of `to-finding`). The module docstring of each step holds its input and output.

## Status words and outcomes (R1)

A step's `status` is one of the runner's six words. Lite's own word is `lite_status` (null when none is named). A stop has one `outcome`, the same in every engine, and a step that goes on has none, except the submit, which goes on with `submitted` or `already_submitted`. A stop with `ok` or `empty` is not an error, but it is a success only after the submit: the ends of a stopped run are given by `oc_common.ledger_end`, below.

| Step and Lite answer | status | continue | outcome |
|---|---|---|---|
| claim: `claimed` | ok | true | |
| claim: `already_claimed`, `not_open` or any other refusal | empty | false | claim_refused |
| claim: the tool is not served | precondition | false | claim_not_served |
| claim: the call failed, or the answer is not a claim of this request | error | false | claim_failed |
| window: built | ok | true | |
| window: the claim cannot give a window | precondition | false | bad_input |
| window: Lite could not be reached | error | false | window_failed |
| submit: `reported` | ok | true | submitted |
| submit: `already_reported` | ok | true | already_submitted |
| submit: any other refusal (`refused`, `invalid`, `lease_lost`, ...) | error | false | submit_refused |
| submit: the tool is not served | precondition | false | submit_not_served |
| submit: the call failed | error | false | submit_failed |
| write: the temporary files written | ok | true | |
| write: a file could not be written | error | false | write_failed |
| any step: input that is not valid | precondition | false | bad_input |

`claim_failed`, `window_failed`, `submit_failed`, `submit_not_served` and `write_failed` are outcomes that R1 does not list: it has no row for a call that failed or an unserved submit. The driver names four more words where R1 and R5 have none: `investigation_failed` (the investigation step could not run), `ledger_failed` (a ledger call that the flow needs failed: `start_run`, `begin_step` or `finish_step`), `step_failed` (a step gave no output) and `submit_in_progress` (another run holds the submit).

`oc_common.ledger_end(status, outcome)` gives the ledger end of a stopped run in one place, the same end as `pick_run_status` of the ledger step gives for that stop (R5): `succeeded` for `submitted` and `already_submitted` only, `incomplete` for a stop with status `ok` or `empty` after the claim and before the submit (`already_succeeded`, `submit_in_progress`), and `failed` for any status of `error`, `unavailable` or `precondition` and for any word not listed.

## The flow, and the parity fixture (R5, R2, R8)

An engine runs the steps in this order: the list call of Lite for each family, `investigation-request-pick`, `oncall-claim`, `oncall-window`, `morning-check-read-collection-log` for each of its `log_reads` (the answers go into `entry.collection_logs`), `morning-check-lite-to-gate`, `collection-health-gate`, `investigation-request-to-finding`, then, only when the gate passed, `investigation-step` (it stops the run with no report only when it answers `error` or `precondition` or gives no output, and the run ends `failed` with `investigation_failed`; the words `unavailable` and `not_collected` go on to a report), `morning-check-check-input` and `number-check` (only after an investigation that went on), then `investigation-report`, `oncall-write-report`, and `oncall-submit` inside the effect key. The run ledger wraps it from the claim on: `start_run` comes right after `oncall-claim` answers `claimed` (run key `<engine>:<execution_id>`, workflow `oncall`; `already_succeeded` ends the flow with no `finish_run`, because that run already ended as succeeded), because Lite's claim is the lock. A poll with no open request, a refused claim and an error before the claim make no ledger call and no `finish_run`. Then `begin_step` for `submit:<request_id>` before the submit (`stale_after_seconds` 900, `take_over_stale` 1, only `go` submits, and `already_done` ends the flow as `already_submitted` with no submit), `finish_step` `finished` after a submit that answered, `failed` only after `submit_refused`, `submit_not_served` or `bad_input` (the report surely did not go), and no `finish_step` after any other end: `submit_failed`, a submit step that gave no output (it may have died after Lite answered), or a step that the runner timed out or killed (the reference driver raises on that, with no further ledger call). Such a key stays begun, as `components/run-ledger/README.md` says for an outcome that is not known: a run that begins it again gets `in_progress`, and a takeover after the stale limit makes a second submit that Lite's own key keeps safe. On the same Lite a run does not get that far after a submit that Lite took: its request is reported, so the next poll finds no open request and the run stops at `no_request` with no ledger call (the takeover cases use a fresh replay for each run, to stand for a request that is open again). The driver reads every `finish_step` answer: when the ledger refuses one, the flow ends `ledger_failed` with a message that names the step and sends `finish_run` with `failed`. The ledger refuses `succeeded` and `incomplete` while a step is begun (error 50022) but takes `failed`, which `components/run-ledger/README.md` gives for a failed workflow, so the step key stays begun for the reaper and the run row ends. Otherwise the run ends with `finish_run`, its `run_status` from `oc_common.ledger_end`.

`tests/flow_driver.py` is that order as test code, with a replay of Lite, the recorded model of lite-replay and a recording ledger stub. `tests/parity.json` is its output for six cases (the submitted report, an invented number, a collector gap, an `already_claimed` claim, `correct_investigation_report` in the allow list, and a number in an earlier report) and a second run with no open request: per case the ordered calls (`step`, `body`, `answer`, `continue`; a call of Lite that the engine makes itself is `lite:<tool>` with `continue` null), the file the submit wrote, the local `.md` and `.json`, and the ledger calls, with the execution id and the figures that differ per run replaced. Each wiring checks its own run against it. Rewrite it with `python engines/oncall/tests/flow_driver.py --print > engines/oncall/tests/parity.json`.

## Test

`python -B engines/oncall/tests/test_oncall_flow.py` runs the driver and checks that it makes the committed `parity.json`, then each rule in words (the order, the ledger calls, a clean stop, the takeover of a begun key after 900 seconds) and plants 18 defects of the driver, one at a time. Every end that the driver picks is checked against `pick_run_status` of the ledger step. `python -B engines/oncall/tests/test_oncall_steps.py`. It starts a replay of `lab-incident-1` for each case and runs the steps against it: the claim served and not served, `claimed`, `already_claimed` and `not_open`, the submit as `reported`, `already_reported`, `refused`, `invalid` and `lease_lost`, the window from `brief.composed_at` with the schedule calls and the entry through `lite_to_gate`, and the local copy: written under temporary names, moved to the final files on `reported` (and on `already_reported` when the final file is not there), and left alone otherwise. The ends of `oc_common.ledger_end` are checked against `pick_run_status` of the ledger step for every stop. It plants 17 defects, one at a time, and each must fail its case.
