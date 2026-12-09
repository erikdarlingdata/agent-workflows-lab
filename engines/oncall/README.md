# oncall

The host steps of the on-call flow (#126, part 4, #131). They are fixed steps that the step runner runs like the steps of `engines/morning-check`: one JSON object in, one JSON object out, exit code 0 when `continue` is true and 1 otherwise. The agent never calls them. The flow order, the run ledger and the engine wiring are later parts.

| Step (`steps.json`) | File | What it does |
|---|---|---|
| `oncall-claim` | `oncall_claim.py` | Claims one request with `claim_investigation_request`, after `tools/list` shows that Lite serves it. |
| `oncall-window` | `oncall_window.py` | Copies the window end from `brief.composed_at` of the claim, reads `get_collector_schedules` for each collector of the family, and builds the entry that `morning-check-lite-to-gate` reads. |
| `oncall-submit` | `oncall_submit.py` | Sends the `submit` of `investigation-report` to `submit_investigation_report`, after `tools/list` shows that Lite serves it. |
| `oncall-write-report` | `oncall_write_report.py` | Writes `reports/oncall/<request_id>.md` and `.json` and never replaces a file that is there. The folder is in `.gitignore`. |

`config.json`: `families` (the families a run may work), `poll_minutes`, `agent_id` (`lab-oncall` in every recording), `collectors` (the collectors to read, for each family) and `max_brief_bytes` (the cap of `to-finding`). The module docstring of each step holds its input and output.

## Status words and outcomes (R1)

A step's `status` is one of the runner's six words. Lite's own word is `lite_status` (null when none is named). A stop has one `outcome`, the same in every engine, and a step that goes on has none. A clean stop (`continue` false with `ok` or `empty`) ends the run as a success.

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
| write: written, or kept because a file was there | ok | true | |
| write: a file could not be written | error | false | write_failed |
| any step: input that is not valid | precondition | false | bad_input |

`claim_failed`, `window_failed`, `submit_failed`, `submit_not_served` and `write_failed` are outcomes that R1 does not list: it has no row for a call that failed or an unserved submit.

`oc_common.ledger_end(status, outcome, claimed)` gives the ledger end of a stopped run (`succeeded`, `incomplete` or `failed`, R5) in one place.

## Test

`python -B engines/oncall/tests/test_oncall_steps.py`. It starts a replay of `lab-incident-1` for each case and runs the steps against it: the claim served and not served, `claimed`, `already_claimed` and `not_open`, the submit as `reported`, `already_reported`, `refused`, `invalid` and `lease_lost`, the window from `brief.composed_at` with the schedule calls and the entry through `lite_to_gate`, and the files written once and never replaced. It plants 13 defects, one at a time, and each must fail its case.
