# workflow-spec

A checker for a workflow file (schema 1): it reads one file and refuses it, with one reason for each problem, before an engine builds anything from it.

| Field | Value |
|---|---|
| Kind | Check. |
| Input | The path of one JSON file, the only argument. The file format is in "The file" below. The checker also reads `engines/step-runner/steps.json`, `engines/lite-replay/tools.json` and `engines/lite-replay/tools-investigation.json` for the names. |
| Output | One JSON document on standard output: `status`, `continue` and `reasons`. A reason is one line, `<rule>: <where>: <why>`, where `<rule>` is a name from "The rules" below. |
| Status words | `ok`: the file was read and judged. `continue` is true and `reasons` is empty when it has no problem, and `continue` is false with one reason for each problem when it has. `precondition`: the file could not be read (no file, not JSON, the wrong number of arguments, or a names file that cannot be read). `error`: the checker failed, and the reason names the exception. `empty`, `unavailable` and `not_collected` are never used. |
| Changes | Nothing. |
| Permissions | Read access to the file and to the three names files. No network, no database. |
| Time limit | None of its own. It reads small files and runs no step. |
| Test | `python components/workflow-spec/test_project_records.py` (the reference `project()` of the trimmed loop form, #276) and `python components/workflow-spec/test_check_workflow.py`. The second checks every file under `tests/valid/` (accepted) and `tests/refused/` (refused with the listed reasons), then plants one defect at a time in a rule and fails when the case that names it still passes. The exit code is 0 when `continue` is true, else 1. |

## Lesson

A workflow file that names a step that is not there, reads an answer that has not been made yet, or loops in a loop fails at run time, on the engine that happens to reach it first. The checker finds these in the file, once, for every engine, and says where.

The checker judges the file alone. It does not run a step, read a tool answer or check a field of an answer: a path such as `build.output.findings` is checked up to its first name, `build`, and the rest is left to the step that writes the answer.

## The file

One table of the keys. An entry is an item of `parts`, `report`, `approval.then` or a `do` list. A key that is not in the table is refused.

| Where | Key | Required | Holds |
|---|---|---|---|
| file | `schema` | yes | The number 1. |
| file | `workflow` | yes | The ledger `workflow_name`, a non-empty string. |
| file | `trigger` | yes | An object: exactly one of `schedule` (a cron line of five fields, UTC, split on a plain space: a tab, a no-break space or two spaces in a row does not separate fields) and `poll_minutes` (a whole number of 1 or more), and `manual` (true or false) if wanted. |
| file | `input` | no | The keys of a manual run, as a list of names: `$run.<key>` reads one of them. |
| file | `parts`, `report` | yes | Lists of entries. They run in this order, then `finish_run`, then `approval`. |
| file | `ledger` | yes | An object with `step` (a `steps.json` name), `start_after` (the id of a step in `parts`, not inside a loop, with no `when` and no `on_false` of `go_on` or `end`: `start_run` runs after it continues) and `run_key` (a path that can be read at that point). It may also have `scheduled_for` and `started_by` (GW21: each a path with the rules of `run_key`, read at `start_after`, whose values `start_run` sends, null when the file leaves one out) and `report` (GW22a: the id of a step of `report`, with no further path, such as the id of the write step: `finish_run` sends that step's whole answer as the run report, which the ledger step reads for the run status; a file without it makes `finish_run` send report null, and a file of a workflow in `REPORT_WORKFLOWS` (`morning-check` and `oncall`, `engines/morning-check/ledger_step.py`) is refused without it, GW25: the ledger step ends a run with a null report as failed, so such a file would fail every night on every engine; any other workflow name keeps `report` optional) and `report_before_start` (GW37: `true` or `false`, default `false`, and anything else is refused. When it is `true`, a clean stop at or before `start_after` runs the entries of `report`, with no `start_run` and no `finish_run`, so a run that never started still writes its run report. A clean stop has status `ok` or `empty` (the two statuses that already exit 0, GW37b) and the default `on_false`: it is a step that decided the run has nothing to do. `on_false: end` there still ends the run with no report, and with the key `false` or left out a stop there ends the run with no report, as before. The run's outcome is the stop record's, and the run exits 0 when its status is `ok` or `empty`. GW37a, GW37b: a stop with any other status at or before `start_after` (`error`, `unavailable`, `not_collected`, `precondition`: a step that crashed or answered a failure) ends the run as it does without the key, with no report, no `start_run`, no `finish_run` and an exit code that is not 0, whatever `report_before_start` says: the exit code and the run log are its record. With the key `true` the checker refuses an `effect` in `report` (GW37b), because an effect records its own step in a started run, and a run that stops before `start_after` never starts one. A run that did start and then stops in its report still gets `finish_run`, as with the key `false`. It is opt-in, so a file that leaves it out does not change; the LangGraph interpreter, the Windmill builder and the n8n generator read it (#147 parts 9b and 9c)). |
| file | `approval` | no | An object with `after` (the id of a step in `parts` or `report`: the step an engine may call again for each wait, GW16), `check` and `decide` (`steps.json` names) and `then` (a list of entries). `decide` is the id of the decide step in `then`. |
| entry | `id` | yes | Letters, digits and `_`, not starting with a digit, and unique in the whole file. |
| entry | `step`, `tool`, `for_each`, `effect` | one of them | `step` is a name in `steps.json`. `tool` is a name in `tools.json` or `tools-investigation.json`. `for_each` is a path to the list to loop over. `effect` is an entry of its own (below). |
| entry | `in` | no | One path for the whole body, or a map of keys to paths, `{"value": ...}` constants and trimmed loops (below). |
| entry | `when` | no | The id of an earlier step. It must continue, or this entry is skipped. A tool or a loop has no `continue`, so it cannot be named. |
| entry | `on_false` | no | `stop` (the default), `go_on`, or `end` (GW34: a stop that ends the run at finish_run with no report, for a `step` of `parts` only). |
| entry | `tries` | no | A whole number of 1 or more. Only on an entry that has `step`. |
| entry | `effect` | one of the kinds | An entry of its own, with no `step`, `tool` or `for_each`, and no key but `id`, `effect` and `when` (GW11, in full in GW31). It holds the ledger's effect claim around a run of earlier entries: `begin_step` runs before the first of `around` and `finish_step` after the last. Its answer is the last ledger answer (or the answer of the around entry that stopped), so a later `when` can name it. The `effect` object has `key` (a path, read as it stands before the first `around` entry), `around` (the entries just before this one in the same list, in list order, with none between), `stale_after_seconds` (required, a whole number from 1 to 86400), `stops` (required, `{"already_done": <outcome>, "in_progress": <outcome>}`: begin_step's answer `already_done` or `in_progress` stops the run with status `ok` and that outcome word, and the around entries do not run), and optionally `prefix` (text put before the key's value, so `submit:` and a request id give `submit:<request_id>`), `step_name` (the step name sent to begin_step and finish_step, default the step of the last `around` entry, required when that entry is not a step), `take_over_stale` (0 or 1, default 1) and `release_on` (a list of outcome words, default none). After the last `around` entry `finish_step` is sent `finished` when the run went on, `failed` when the run stopped at an around entry with an outcome in `release_on` (the effect did not happen, so the key is freed), and nothing for any other stop (the effect may have happened, so the key stays started until its stale limit). An outcome word is lower case letters, digits and `_`, starts with a letter and is at most 64 characters. An `around` entry has no `when` of its own (the effect's `when` skips the claim and all of them) and no `on_false: go_on` (a skipped or gone-on entry would send `finish_step` `finished` for an effect that did not run); `on_false: end` stays allowed. The `when` of an effect entry reads what ran before the first `around` entry, and skips the claim, the around entries and the finish. An effect in `parts` comes after `ledger.start_after`: begin_step needs a started run. An effect is an entry of `parts` or `report`, never in the `do` list of a loop and never in `approval.then`. |
| `for_each` entry | `as` | yes | The name of the item in the `do` list. No id of the file may use it. |
| `for_each` entry | `do` | yes | A list of entries. None of them has `for_each`: a loop in a loop is refused (GW15), so a file loops once over flat rows. |
| `for_each` entry | `key`, `collect` | no | `key` is a path that names each item's record. `collect` is the id of an entry in `do`: only that entry's answers are kept. |

A path is `<id>.field`, `<as>.field`, a bare `<as>` (the whole item, as `family: "fam"` in `workflows/oncall.json`), `$run.<key>` or one of `$engine`, `$execution_id`, `$run_key`, `$run_at`, `$now` and `$resume_url`. A `$` value has no fields. `$run_key` is `<engine>:<execution_id>` (GW3). An `<id>` is readable when it runs earlier on every path: it is an entry before this one in the same list, or before the loop or section that holds this one. An entry inside a loop is readable only inside that loop, in later entries of its `do` list. The loop itself is readable after it, by its own id, as a whole in `in`, `for_each` and `key`, and those three may not read a field of a loop (`each.x`, as the whole body or as the value of a key of `in`), because a loop's value is a list of the per-item results and `each.x` names nothing (#325, rules `path-in`, `path-for-each` and `path-key`). An effect's `key` and `ledger.run_key`, `ledger.scheduled_for` and `ledger.started_by` may not read a loop at all, neither whole (`each`) nor with a field (`each.x`): each is one value, and the ledger step refuses a list before any SQL (#325, #334, rules `path-effect` and `path-run-key`). Read a field of a step's output there, `$run.<key>` or a `$` value (and, in an effect key inside the loop, the `as` name). The `as` name is readable only in the `do` list, and in `key`.

### A trimmed loop in `in` (#276)

A step that reads only a few parts of the records of a loop can be given just those parts. A value of a map `in` (not the whole-body path) may be `{"path": <loop id>, "keep": [<name>, ...], "drop": [<dotted path>, ...], "where": {"field": <dotted path>, "equals": <path>}}`, and the step gets the records of that loop with some left out and each record that is left cut:

- `path` is the id of a `for_each` entry that has no `key` and no `collect`, and that is readable here by the rules above (a loop is readable after it, by its own id). Nothing else is a loop: a step, a tool, an `as` name, a path with a dot and a `$` value are refused.
- `keep` (optional) is a non-empty list of distinct names, each the loop's `as` or the id of an entry of its `do` list, with no dot. A record keeps only those keys.
- `drop` (optional) is a non-empty list of distinct dotted paths of names. The first name is the loop's `as` or the id of a `do` entry, and when `keep` is given it is one of the names kept. Each path removes its last part from every record.
- `where` (optional) is an object with exactly the keys `field` and `equals`. `field` is a dotted path of at least two names, and its first name is the loop's `as` or the id of an entry of its `do` list (`row.server` for a loop `as` `row`). `equals` is a path with a dot that can be read at this entry by the rules above (`srv.server` in a loop `as` `srv`), and not a `$` value or a loop id. A step in a `for_each` over servers gives each call only its own server's records with `{"path": "logs", "where": {"field": "row.server", "equals": "srv.server"}}`, so a body does not grow with the number of servers.
- At least one of `keep`, `drop` and `where`, and no other key.

`project_records.py` holds the reference function `project(records, keep=None, drop=None, where=None)` (`where` is `(field_parts, value)`), and each engine's test compares what the engine gives with it. The rules, which every engine matches byte for byte: a value that is not a list (null, when the loop did not run) comes back as it is, with or without `where`. `where` runs first, and `keep` and `drop` cut the records that are left. A record stays when it is an object, `field` reaches a string through objects, and the value of `equals` is a string equal to it. The test is exact string equality, with no case folding and no trimming, so the servers `LAB-A` and `lab-a` each read only the records of their own exact name (`controls.name_key` folds case, JavaScript has no casefold, and the engines could not match it byte for byte). A record that is not an object is left out, and so is a record whose field is missing, is not a string, or is reached through something that is not an object. When `equals` does not resolve, or its value is not a string, no record stays and the result is `[]`. Two records for one exact name are both kept. Without `where`, a record that is not an object comes back as it is. `keep` filters the keys of a record in the record's own order, never in the order of `keep`, and never adds a key the record lacks. `drop` removes the last part of each path, and a part that is missing or is not an object changes nothing, the siblings stay. The order of the records is kept, and the input is never changed. The checker accepts the form since #276, and an engine builds it only once its own part of #276 has landed: until then the engine refuses the file that uses it.

## The rules

Each rule has one valid and one refused file under `tests/`, and the test plants a defect in it.

| Rule | Refuses |
|---|---|
| `file-shape` | A file that is not an object, a key that is not in the table, a missing required key, a `schema` other than 1, a bad `workflow`, `input`, `ledger` or `approval` object, a `ledger.report_before_start` that is not `true` or `false` (GW37), a ledger with no `report` in a file of `morning-check` or `oncall` (GW25), and lists and objects nested deeper than 32 levels (see "Limits"). |
| `trigger` | A trigger with both or neither of `schedule` and `poll_minutes`, a cron line that is not five fields separated by plain spaces, a key that a trigger does not have, a `poll_minutes` below 1, a `manual` that is not true or false. |
| `entry-kind` | An entry that is not an object, a bad `id`, none or more than one of `step`, `tool` and `for_each`, a key that an entry does not have. |
| `unique-id` | An id used twice, in any section or inside a loop. |
| `step-name` | A `step`, `ledger.step`, `approval.check` or `approval.decide` that is not in `steps.json`. |
| `tool-name` | A `tool` that is in neither Lite tools file. |
| `on-false-word` | An `on_false` that is not `stop`, `go_on` or `end`, or an `end` inside a loop, on a tool, in `report` or in `approval.then`. |
| `tries-only-on-step` | `tries` on a tool or a loop, or below 1. |
| `for-each-shape` | A loop with no `as`, an `as` that an id uses, a `do` that is not a list, and `as`, `do`, `key` or `collect` on an entry that is not a loop. |
| `nested-for-each` | A `for_each` in a `do` list (GW15). |
| `path-in` | A path in `in` that is not an earlier id, an `as` name in scope or an allowed `$` value, a path with a field after the id of a loop (`each.x`, #325), and a constant that is not `{"value": ...}`. |
| `path-in-trim` | A trimmed loop (#276) whose `path` is not the id of a loop readable here (a step, a tool, an `as` name, a path with a dot, a `$` value, an id that does not run earlier), a loop with `key` or `collect`, a `keep` or `drop` that is not a non-empty list of distinct names, a `keep` name that is dotted or is not the loop's `as` or an id of its `do` list, a `drop` whose first name is not one of those or is left out by `keep`, a `where` that is not an object with exactly `field` and `equals`, a `field` that is not a dotted path of at least two names or whose first name is not the loop's `as` or an id of its `do` list, an `equals` that is not a path with a dot, is a `$` value or a loop id, or cannot be read at this entry, a form with none of `keep`, `drop` and `where`, a key besides `path`, `keep`, `drop` and `where`, and the form as the whole-body `in`. |
| `path-when` | A `when` that is not the id of an earlier step. |
| `path-for-each` | A `for_each` path that does not point back, or has a field after the id of a loop (`each.x`, #325). |
| `path-key` | A `key` that does not point back, or has a field after the id of a loop (`each.x`, #325). |
| `path-collect` | A `collect` that is not an id in the loop's own `do` list. |
| `path-run-key` | A `ledger.run_key`, `ledger.scheduled_for` or `ledger.started_by` that reads anything that runs after `start_after`, and a `$now` in any of the three (GW24: a reading of the clock is no run key, schedule time or starter; `$run_at`, a path or an id named `now` stay accepted), and a `$` value that the ledger step cannot take in the role (#341, the table in `LEDGER_DOLLAR_FITS`, from the ledger step's own rules: `ledger.run_key` takes `$engine`, `$execution_id`, `$run_key` and `$run_at`, so `$resume_url`, a link, is refused. `ledger.scheduled_for` takes only `$run_at`, the one `$` value that is a time. `ledger.started_by` takes no `$` value, because it takes only `schedule`, `manual` or `retry` (GW24b: `$engine` is the name of the engine), so give a path to one of those words. `$run.<key>` is accepted in each, as the checker cannot know its value), and any of the three that reads a loop, whole (`each`) or with a field after its id (`each.x`, #325, #334: a loop's value is a list, and the ledger step refuses a list for a run key, a schedule time or a starter). |
| `path-report` | A `ledger.report` that is not the id of a step of `report` alone: a path with a field (`write.output`), a `$` value (`$now`), a step of `parts`, the `as` name of a loop, a loop or a tool of `report`, an id inside a loop, or a name that is not an id of the file. |
| `path-effect` | An `effect` that is not an object, a key it does not have, a missing `key`, `around`, `stale_after_seconds` or `stops`, a `stale_after_seconds` that is not a whole number from 1 to 86400, a `take_over_stale` that is not 0 or 1, a `prefix` or `step_name` that is not text of letters, digits and `: . _ + -`, a `stops` that is not `{already_done, in_progress}` of outcome words, a `release_on` that is not a list of outcome words, a missing `step_name` when the last `around` entry is not a step, an effect entry with a key besides `id`, `effect` and `when`, a `when` that names an `around` entry, an `around` entry with a `when` or `on_false: go_on`, an effect in `parts` that starts at or before `ledger.start_after`, an effect in `report` when `ledger.report_before_start` is `true` (GW37b), an effect in the `do` list of a loop (every engine refuses it: a retried item would claim its key again), an effect in `approval.then` (`finish_run` has ended the run before it, so its `begin_step` fails every time), an `around` that is not a run of earlier entries of the list ending at the entry just before the effect entry (or names no entry), or a `key` that is `$resume_url` or `$now` (#341: the ledger step takes an effect key of 1 to 200 letters, digits and `: . _ + -`, and a link is not that, while `$engine`, `$execution_id`, `$run_key` and `$run_at` fit, and `$now` does not: each engine reads the clock again, so a pick-up or the finish gets another key and the effect can run twice), or a `key` that reads what runs after the first of them or reads a loop, whole (`each`) or with a field after its id (`each.x`, #325, #334: both engines send null for it, and the ledger step refuses that for an effect key). |
| `dollar-values` | A `$` value other than the ones above, a `$run.<key>` whose key is not in `input`, and a `$` value with a field, or with a dot and no field (`$now.`). |
| `section-order` | A path in a section that reads an id of a later section (`parts` reads `report`, `report` reads `approval.then`), and a `ledger.run_key`, `ledger.scheduled_for` or `ledger.started_by` that reads one, and a `ledger.report` that is an id of `approval.then` (or `decide`). |
| `ledger-start-after` | A `start_after` that is not a step of `parts`, or is inside a loop, in `report` or in `approval.then`, or a step with a `when` or with `on_false` `go_on` or `end` (`start_run` runs only after the step continues, and the LangGraph interpreter refuses such a file). |
| `approval-after` | An `approval.after` that is not a step in `parts` or `report`. |
| `engine-id` | An id that an engine keeps for itself (GW38), at any depth. The list is below. |

## Ids an engine keeps for itself

The rule (GW38): the checker refuses every id that any engine keeps for itself, from one list (`ENGINE_IDS` and `ENGINE_ID_PATTERNS` in `check_workflow.py`), with the engine that keeps each name. The reason names the engine. An engine may keep its own refusal as a second guard, but it adds no name the checker does not have. A test in each engine's own tests builds a file with every name that engine keeps and checks that the checker refuses it, so a new engine name with no checker entry fails there. The approval step's own id, `decide`, is not on the list: `unique-id` keeps it as before. No file in `workflows/` uses any of these names.

| Engine | Names it keeps | Where it comes from |
|---|---|---|
| langgraph | `wait_for_approval`, `start_run`, `finish_run`, `stopped` | `ENGINE_NODES` of `engines/langgraph/interpreter.py`, the nodes of the graph |
| langgraph | `request`, `stop`, `answer`, `resume_check`, `call_check`, `ran_out` | `STATE_KEYS` of the interpreter, the keys of the graph's state |
| langgraph | any id that starts with `_` | the rest of `STATE_KEYS` (`_run_at`, `_start` and the others), the `_begin_<id>` node and the `_began_<id>` key of an effect, and the `START` and `END` of the graph |
| windmill | `engine_run`, `start_run`, `finish_run`, `run_stop`, `run_failed`, `wait_loop`, `wait_for_approval`, `answer`, `check_resume`, `wait_end`, `decide_input`, `stop` | `RESERVED` of `engines/windmill/workflow_flow.py` |
| windmill | `run_failed_stop`, `parts_end`, `report_runs`, `finish_run_stopped`, `start_run_stopped`, `finish_run_continues`, `start_run_continues`, `approval_after`, `approval_runs` | the other module ids that `build()` makes with a fixed name |
| windmill | `arm<N>_export` (`arm1_export`, `arm2_export` and so on) | the module that exports the ids of a numbered arm in `build()` |
| windmill | `run_stop_at_<id>`, `run_failed_at_<id>`, `run_failed_stop_at_<id>`, `run_end_at_<id>`, `arm<N>_export_at_<id>` | the modules of the copy of `report` that the builder runs at a clean stop before `start_run` (GW37, #147 part 9b) |
| n8n | `Schedule`, `Stopped` | the node names of `engines/n8n/generate.py` that are one word. Every other node name of the generator holds a space or a comma, which an id cannot |

### An id that is another id plus a suffix of the Windmill builder (#277)

`engines/windmill/workflow_flow.py` makes some module ids from the id of an entry and a suffix of its own, and a flow holds one module of each id. The checker refuses an id that equals another id of the same file plus a suffix that the builder gives that other entry (`a` with a `when` and `a_skipped`, in either order). The table is `WINDMILL_ID_SUFFIXES` in `check_workflow.py`, and a suffix is given only to the kind of entry in the second column, so `submit` and `submit_effect` still pass. `<N>` is any number.

| Suffix | Kind of entry that gets it |
|---|---|
| `_now` | a step whose `in` holds `$now` |
| `_call` | a step or tool with a `when` |
| `_skipped` | any entry with a `when` |
| `_loop` | a `for_each` with a `key`, a `collect` or a `when` |
| `_keyed` | a `for_each` with a `when` and a `key` or a `collect` |
| `_record<N>` | a `for_each` |
| `_continues` | a step that stops its list (`on_false` stop or end, the default), and an `effect` |
| `_stopped<N>` | a step that stops its list, and is not inside a `for_each` or an `effect.around` |
| `_stopped`, `_key`, `_begin`, `_finish`, `_end<N>` | an `effect` |
| `_began` | an `effect` with a `when` |
| `_release<N>`, `_finish_failed<N>`, `_finish_failed<N>_skipped`, `_finish_failed<N>_if` | an `effect` with `release_on` and an `around` entry that stops its list |
| `_at_<stop>` | an entry of `report` when `ledger.report_before_start` is `true` (GW37, #147 part 9b). The copy of `report` that runs at a clean stop before `start_run` makes each module of `report` again. Each id gets `_at_` and the id of the stop at its end. So the entry `write` gets `write_at_<stop>`, and `write_now_at_<stop>` when its `in` holds `$now`. `<stop>` is a step of `parts`, outside a loop, up to and with `start_after`, whose `on_false` is `stop`. Any other end, such as `write_at_noon`, passes. |

A name that an engine makes from an id of the file is not on the list. The n8n names hold a comma (`<id>, loop`), so no id can meet them. A Windmill module id such as `<id>_skipped` meets another id only when two ids of one file differ by that suffix. The checker refuses that pair by the table above, and the builder refuses the file as a second guard (`module()` in `workflow_flow.py`).

## Limits

Lists and objects may nest 32 levels deep (a real file is about 8: a loop adds 2). A file nested deeper is refused whole with one `file-shape` reason and no other, because the rules recurse into a file and a file shaped to overflow the stack would otherwise end as status `error`. JSON that the parser itself cannot read for its depth is judged the same way: status `ok`, one `file-shape` reason. The limit costs no valid file anything, since a loop in a loop is refused already (GW15) and a file needs one level of loop. It does change the reasons of a file with loops 16 deep or more: it gets the depth reason and not the `nested-for-each` ones.

Time grows with the square of the length of one list of entries, because each entry rebuilds the names it can read from the entries before it. A list of tens of entries, which is what a workflow is, takes no time. Thousands of entries in one list take seconds. The checker keeps the simple scope walk and does not speed it up.

## Use

```
python components/workflow-spec/check_workflow.py <workflow file>
```

```json
{"status": "ok", "continue": false, "reasons": ["step-name: parts[1] (gate): step 'no-such-step' is not in steps.json"]}
```

An engine part reads the file only after this check answers `continue` true.
