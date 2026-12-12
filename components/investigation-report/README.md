# investigation-report

Makes the arguments of Lite's `submit_investigation_report` from the claim, the collection health gate, the investigation and the number check, and says `needs_person` whenever any part was not read or not checked.

| Field | Value |
|---|---|
| Kind | Fixed step. |
| Input | One JSON document on standard input, or the path of a JSON file as the only argument. It holds `claim`, `gate`, `investigation` and `number_check`. "Input" below pins every field that the step reads. |
| Output | One JSON document on standard output: `status`, `continue`, `outcome`, `submit` (the arguments for `submit_investigation_report`, or null) and `reasons`. The exit code is `0` when `continue` is `true` and `1` otherwise. |
| Status words | Two of the runner's six words. `ok`: the step made a report. A report with the verdict `needs_person` is `ok` with `continue` `true`, because the report must still be submitted. `precondition`: the input is not valid, so no report was made. `error`: the step itself failed. It never returns `empty`, `unavailable` or `not_collected`. The table "Status, continue and outcome" gives each pair. |
| Changes | Nothing. It reads its input and writes standard output. It makes no call to Lite and writes no file. The submit is a call of a later step, and the key that makes a second submit safe is that step's own, `submit:<request_id>`. The same input gives the same output. |
| Permissions | None. It opens only the input file, when one is named. It opens no database or network connection. |
| Time limit | None of its own. It does no I/O beyond its input, so the engine's step limit applies. The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/investigation-report/test_report.py`. It runs every case in `cases/` (at least 123), checks that every submit has the seven arguments of Lite and stays inside Lite's limits, checks the command line, and plants 98 known defects one at a time, such as "the gate is not read", "an unsupported number is not read", "the agent's text goes out when the number check did not pass" and "a proposed_note is sent". It fails if any case gives the wrong result, if the folder holds fewer cases than it should, or if a planted defect passes every check. |

## Lesson

The report is what a person reads first, and it can be wrong in two ways that a model's own answer hides. It can say `false_positive` about something that was never read, because a collector had a gap or a tool did not answer. And it can carry a number that no tool returned, because the number check stopped the write-up and nobody acted on it. This step decides what the report says is true. It takes the verdict from the model only when every part was read and checked, and it sends the model's text only when the number check passed. Otherwise it sends a fixed text that names the problem and the numbers that were not found, and no text of the model. It names a tool, a part or a field only when that name is in the data of the calls (see "Evidence" and "The fixed text"), writes a bad status or verdict as its type, and writes a number the model cited only as a number.

## What it sends and what it never sends

It sends exactly seven arguments of `submit_investigation_report`. The step makes no call itself.

| Argument | What the step puts there |
|---|---|
| `request_id`, `claim_id` | Copied from the claim answer. |
| `report_format` | `1`. |
| `verdict` | `needs_person`, or the agent's verdict when every part was read and checked. |
| `root_cause`, `summary` | The agent's `summary` (trimmed, 4,000 UTF-16 units at most, which is how Lite counts) when the text may go out, else the fixed text. Both arguments hold the same text, because the investigation step writes one write-up and no separate root cause. |
| `evidence` | The text of a JSON array (Lite takes a string), one entry for each tool, see "Evidence". |

It never sends any of these:

- `action_proposals`. Lite refuses it at Level 1.
- `proposed_note`, `links`, `family_of`, `queries_run` and `follow_up_at`.
- A `proposed_fix`. The step never reads it, so no word of it reaches the output. Writing it to a local file, marked "for a person, not sent", is the job of the step that writes the local report.
- The agent's text, when the number check did not pass, when the gate did not pass, when the data of the calls was cut, when a cited value is not in the data of its tool, when the write-up cites no evidence, when the write-up says `ok` and the step says another word, when the answer cannot be read (an evidence item that is not a tool, a field and a value, for one), or when the text is empty or longer than Lite takes. It also sends no value that the agent cited in those cases, and no part name, tool name or field name that is not a name in the data of the calls (a tool in `tool_data`, a key of that tool's answer). The `input` of a call is what the agent sent, so no argument is sent in those cases either.
- A `false_positive` or a `real` verdict when any part was not read or not checked.

## Input

The engine passes the output of each earlier step unchanged. The step reads only the fields below. It ignores every other field of `claim`, `gate`, `number_check` and `investigation` (the cost, the model, `number_check_input`, a `proposed_fix`, and so on). A field at the top level that is not one of the four makes the input a `precondition`.

| Field | Required | What the step reads |
|---|---|---|
| `claim` | Yes | The answer of `claim_investigation_request`. `claim.status` must be `claimed`. `claim.request_id` and `claim.claim_id` must be GUIDs written with hyphens. The server, its display name and the window of the finding are read from the claim, not from the agent's write-up: the server is `claim.brief.request.server`, the display name is `claim.brief.request.display_name` (text, else none), and the window ends at `claim.brief.composed_at` as Lite wrote it and starts one hour earlier (the reading of `components/investigation-request`). A claim with no `brief.request.server` or no `brief.composed_at` that reads as a time with a zone is still reported, but no call counts as data for a cited value. |
| `gate` | Yes | The output of `collection-health-gate`. `gate.status` is one of the six words and `gate.continue` is true or false. The gate passed when its status is `ok` and `continue` is `true`. |
| `number_check` | No | The output of `number-check`, or null (or left out) when it did not run, as when the gate stopped the run. `status` is one of the six words, `continue` is true or false, and `unsupported`, when given, is a list of objects whose `number` is text. The check passed when its status is `ok` or `empty`, `continue` is `true` and `unsupported` is empty. No output is a check that did not pass. |
| `investigation` | No | The output of `investigation-step` as the runner gives it, or null (or left out) when it did not run. `status` is one of `ok`, `unavailable`, `not_collected`, `precondition` and `error`. `result` is an object, null or left out (its `server`, `window_start` and `window_end` are not read: the runner checks that they are the ones of the finding, and the calls that are for the finding are told by the claim). `tool_data_truncated` is true or false (left out is not false: the data is then not known to be whole). `tool_data` is a list of objects with `tool` (text), `input` (an object) and `is_error` (true or false), and `result` (any JSON). |
| `investigation.result` | | The agent's own answer. The step treats it as untrusted text and never stops on its shape: an answer that cannot be read gives `needs_person` and the fixed text. It reads `status`, `summary` (text), `verdict`, `evidence` (a list of `tool`, `field` and `value`, a value being text, a number or a flag) and `could_not_check` (a list of `part` and `tool_status`, one of the seven words of the investigation step). Only this step reads `verdict`, and no engine branches on it. |

A problem in `claim`, `gate`, `number_check` or `investigation` outside `result` is a `precondition`, with one line in `reasons` for each problem, because those come from code and not from a model. Arrays and objects nested deeper than 120 levels are not read.

## Output

| Field | Meaning |
|---|---|
| `status` | `ok`, `precondition` or `error`. |
| `continue` | `true` when a report is ready to submit, whatever its verdict. |
| `outcome` | `null` when `continue` is `true`. `report_not_made` when it is `false`. The one outcome word of a stop, the same in every engine. |
| `submit` | The seven arguments, or null when no report was made. |
| `reasons` | One line for each rule that fired, in the order the rules run: `the gate did not pass: status not_collected`, `the investigation status is unavailable, not ok`, `could_not_check has 1 part(s)`, `the number check stopped the write-up: 1 number(s) not in the data`, `no verdict came back`, and so on. When no rule fired it is `every part was read and checked: the verdict of the agent, real, is kept`. For a `precondition` or an `error` it holds the problems. |

### Status, continue and outcome

| What happened | status | continue | outcome | exit code |
|---|---|---|---|---|
| A report is ready and every part was read and checked: the agent's verdict, its text and its evidence | `ok` | `true` | null | 0 |
| A report is ready with the verdict `needs_person`, for any reason below | `ok` | `true` | null | 0 |
| The input is not valid: no report | `precondition` | `false` | `report_not_made` | 1 |
| The step failed: no report | `error` | `false` | `report_not_made` | 1 |

The step runner reads the status and `continue` from this output only when the status is one of its six words, `continue` is true or false, the exit code is `0` when `continue` is `true`, and `error` is never `continue`. The test applies that rule to every case. `needs_person` is never a status word: it is the verdict inside `submit`.

## The rules

### The verdict

The verdict is `needs_person` when any of these holds:

- The gate did not pass.
- The investigation did not run, its step status is not `ok`, its write-up status is not `ok`, its answer cannot be read, or the data of its calls was cut (`tool_data_truncated`).
- `could_not_check` has an entry.
- The number check did not pass: no output, a status other than `ok` or `empty`, `continue` not `true`, or an unsupported number.
- A cited value is not in the data of the calls (see "Evidence"), the write-up cites no evidence, its summary is empty or longer than 4,000 UTF-16 units (Lite counts a character outside the basic plane as two, refuses a longer text and never cuts it), or the evidence with the cited values is over Lite's limits (50 items, 1,000 UTF-16 units in a text, 32,768 bytes, no bare NaN or Infinity). The fixed text goes out then, with no argument.
- No verdict came back: the agent's `verdict` is missing, null, or not `real`, `false_positive` or `needs_person`.

Otherwise the verdict is the agent's. So `false_positive` goes out only when every part was read and checked.

### The text

`root_cause` and `summary` carry the agent's summary only when all of these hold: the gate passed, the number check passed against the whole data (it ran, and the data of the calls was not cut), the write-up can be read (it has a summary text, its evidence is a list in which every item is a tool, a field and a value, and `could_not_check` is a list of parts and status words), the evidence that the agent cites is in that data, the write-up cites evidence, the summary is not empty, not over 4,000 UTF-16 units and holds no character of Unicode category Cc (control), Cf (format: bidi controls such as U+202E, zero-width characters such as U+200B and U+FEFF), Zl (U+2028) or Zp (U+2029) but a line feed, a carriage return or a tab, the evidence with the cited values is within the limits of Lite, and the write-up does not say `ok` while the step says another word. Otherwise both carry a fixed text. It starts `Could not check.`, then one sentence for each problem (made by the step from words it holds, status words and shapes it checked), then `The summary that the agent wrote is not sent. A person must look at this request.` The numbers that the number check could not find are named, ten at most, and only in the shape of a number (at most 40 characters, all of them digits, letters or `+-.,:/%`, no spaces, the whole text matched). Any other form is written `a number in a form that cannot be shown`. A part goes in only when it is the name of a tool in `tool_data` and a bare tool name, else it is written `a part the agent named`. A tool is named the same way (else `a tool the agent named`), and a field only when it is a key of the answer of that tool (else `a field not in the answer`). A cited whole number of more than 20 digits is named by its shape (`a number of 4100 digits`). A status of the write-up or a verdict that is not one of the words is written as its type (`a text`, `a number`, `a flag`, `a list`, `an object`), never as its value. The fixed text and the reasons hold none of the summary of the agent, only the names and numbers above in the shapes checked. No fixed text that the step sends holds an apostrophe (`'` or a right single quotation mark): Lite's `maskLiterals` setting masks the text from an apostrophe to the next one, or to the end of the text, as a SQL literal when a report is read back, so one unclosed apostrophe would cut the sentence (#214). The sentences are worded without one, and a test checks the text of every case. When the fixed text is longer than Lite takes (4,000 UTF-16 units), a shorter fixed text goes out: `Could not check. The fixed text of this report was too long to send.` and the closing line.

The agent's text goes out when the investigation could not read a part and says so, because the number check passed on it. The verdict is `needs_person` then. It does not go out when the write-up says `ok` and the step says another word: the runner turns the step status to that word when the write-up hides a failed read, so the write-up was overruled, and the fixed text says so.

### Evidence

Lite wants `{tool, arguments, key_numbers, basis}` for each entry, at least one entry, at most 50, no string over 1,000 UTF-16 units and at most 32,768 bytes in all.

- When the text may go out: one entry for each call that holds a cited value, in the order first cited. `arguments` are the arguments of that call (the first call of the tool that gave an answer for the server and the window of the finding and holds the cited field with the cited value), from `tool_data`, but only those whose name is one of the argument names of the tools in `components/investigation-step/tools.json` (`server_name`, `hours_back`, `database_name`, `as_of`, `limit`, `top`, `bucket_minutes`, `collector_name`, `wait_type`, `tag`, `min_dop`, `full_text`, `full_detail`, `full_graph`, `parallel_only`) and whose value is a flag, a whole number of at most 15 digits, a plain decimal, or a text of at most 128 UTF-16 units made of letters, digits and `_.:+-\`. Anything else in the input is dropped, because the input is the agent's own text. `key_numbers` are the cited values as `field=value` pairs joined with a comma. A text value is written as JSON text, quotes and escapes included (`top_database="a, b=2"`), so a name that holds a comma and an equals sign never reads as a further pair. A cited text or a cited key with a character of category Cc, Cf, Zl or Zp is not cited: it counts as a value not found. A key that is not shaped as a field name (letters, digits, `_` and `.`, at most 64) is written as JSON text too (`"a, b=2"=42`). A `list_servers` call with no arguments is data for a cited value, as it names no server. A top-level key of an answer that repeats an input of the same call, by name and by value (`hours_back`, `server_name`, `as_of`, as `without_echoed_inputs` of `engines/morning-check/check_input.py` reads them: the step holds a copy of that rule, because a component never imports an engine, and a test runs both on the same values and fails when they differ), is not part of the answer for a cited value: Lite repeats the window that the agent asked for, so such a key holds nothing that Lite measured. `basis` is `verified`. A call is for the finding when its `server_name` is the server of the claim (`claim.brief.request.server`) or its display name (`claim.brief.request.display_name`), each stripped and case folded, as Lite takes either and `check_input` counts both, and, unless the tool is `list_servers`, `get_collection_health` or `get_object_locking`, its `as_of` is the end of the window (`claim.brief.composed_at`) and its `hours_back` is 1. `as_of` is read as `check_input` reads it: `YYYY-MM-DDTHH:MM[:SS[.fraction]]` with a capital `T` and then `Z` or an offset (a space, a lower-case `t` or `z`, the basic form and a time with no zone do not count). `hours_back` is a whole number, a float that is a whole number (`1.0`), or text of digits (`"1"`), and never a flag. The server and the window are those of the claim and never the ones the write-up says, so a write-up that names another server does not move which calls count. A display name that is the name of another server is not told apart: this step has no `list_servers` answer to compare it with. A cited value must be, exactly, a number, text or flag under the cited field in the result of a call of that tool that gave an answer, the field being a key at any depth of that result, and its value being the cited value or a list directly under the field that holds it (`17` and `17.0` are the same number, `true` and `1` are not, and a value that is only under another field is not found). A value that is not, or a cited tool with no such call, stops the text, as above, and the step names it. Pairs that do not fit in 1,000 UTF-16 units are counted (`... (31 more not shown)`), never cut.
- When the text may not go out: one entry for each tool that was called, from the names in `tool_data` alone, with `arguments` `{}`, `key_numbers` `not checked` (or `status=error` when every call failed) and `basis` `inferred`. No cited value of the agent and no argument of its calls is in it.
- A part that was not read: one entry with the part name (only when it is the name of a tool in `tool_data` and a bare tool name, else `a part the agent named`) and `key_numbers` `status=<the status word>`, `basis` `inferred`. At most 20 are listed.
- A gate that did not pass: one entry `collection-health-gate` with `status=<word>`, `basis` `verified`.
- When nothing else is listed: one entry `investigation-step` with its status word, or `not_run`.

`basis` is `verified` only for a value that was found in the data of a call, and for the status of the gate. Everything else is `inferred`, which Lite shows apart.

## Use

A workflow runs `claim_investigation_request`, the gate, the investigation step, the check of its input and `number-check`, then this step with their outputs unchanged, then a fixed step that calls `submit_investigation_report` with `submit` as its arguments. When the gate stops the run, the workflow passes null for `investigation` and `number_check` and still runs this step, so the request gets a `needs_person` report.

Input (made-up test values):

```json
{
  "claim": {"status": "claimed", "request_id": "11111111-2222-3333-4444-555555555555", "claim_id": "66666666-7777-8888-9999-000000000000"},
  "gate": {"status": "not_collected", "continue": false, "result": "could not check", "messages": ["blocked_process_report: no successful run in the window"]},
  "investigation": null,
  "number_check": null
}
```

Output:

```json
{
  "status": "ok",
  "continue": true,
  "outcome": null,
  "submit": {
    "request_id": "11111111-2222-3333-4444-555555555555",
    "claim_id": "66666666-7777-8888-9999-000000000000",
    "report_format": 1,
    "verdict": "needs_person",
    "root_cause": "Could not check. The collection health gate did not pass (status not_collected), so the data was not known to be whole. The investigation did not run. The summary that the agent wrote is not sent. A person must look at this request.",
    "evidence": "[{\"tool\":\"collection-health-gate\",\"arguments\":{},\"key_numbers\":\"status=not_collected\",\"basis\":\"verified\"}]",
    "summary": "Could not check. The collection health gate did not pass (status not_collected), so the data was not known to be whole. The investigation did not run. The summary that the agent wrote is not sent. A person must look at this request."
  },
  "reasons": ["the gate did not pass: status not_collected", "the investigation did not run"]
}
```

The `cases/` folder holds an input for each rule above and for each kind of bad input, with the result that the step must give. Each case says in its `description` what it proves.

## Where the arguments come from in Lite

The names, types and limits come from Lite's code (`Lite/Mcp/McpInvestigationTools.cs` and `PerformanceMonitor.Common/Investigations/`). The test pins them as constants and checks every submit against them.

- Arguments and their order: `SubmitInvestigationReport`, `McpInvestigationTools.cs` lines 292 to 306. The required ones: `SubmitReportRequired`, `InvestigationToolCore.cs` line 40.
- Verdicts `real`, `false_positive` and `needs_person`: `InvestigationToolCore.cs` line 44. Limits: summary 4,000 (line 50), root cause 8,000 (line 53), evidence items 50 (line 56), a string in evidence 1,000 (line 59), evidence 32,768 bytes (line 63).
- The checks that refuse a report (`invalid`): `ValidateReport`, `InvestigationToolCore.cs` lines 167 to 200, and `ValidateEvidence`, lines 312 to 362: every item has `tool`, `arguments`, `key_numbers` and, for a submit, `basis` of `verified` or `inferred`. The refusal of `action_proposals`: lines 194 to 197.
- `evidence` is a string parameter that holds a JSON array: `McpInvestigationTools.cs` line 299.
- `report_format` must be one that the claim lists in `report_formats` (today `1`). This step sends `1` and does not read `report_formats`: `InvestigationFormats.cs` line 22, and the claim answer, `McpInvestigationTools.cs` line 220.
- The claim answer's `status`, `request_id` and `claim_id`: `McpInvestigationTools.cs` lines 214 to 216.
