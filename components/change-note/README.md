# change-note

Writes the note of one change from the output of `change-verdict`, and decides nothing. The verdict line is the verdict of `change-verdict`, copied. What the agent wrote can be in the note, and only when its investigation finished (status `ok`) and its numbers were checked.

| Field | Value |
|---|---|
| Kind | Fixed step. It reads only its JSON input and makes no call to Lite, to the ledger or to a file. A host step writes the note (step 15). |
| Input | One JSON object: `server`, `as_of`, `set` (the entry of `change-candidates` `sets`), `gates` (the two gates of step 8, or `null` for a set that was not placed), `verdict` (the whole output of `change-verdict`) `investigation` (the output of `investigation-step`, or `null`) and `number_check` (the output of `number-check`, or `null`). See "Input". |
| Output | One JSON object: `status`, `continue`, `note` (the note as data, the content of the `.json` file), `markdown` (the same note as text, the content of the `.md` file) and `reasons`. |
| Status words | `ok` when the note was written. `precondition` when the input is not the shape: every problem is listed, and there is no note. `error` only when the step itself cannot run. The step never returns `empty`, `unavailable` or `not_collected`: a failed gate or a missing read is a verdict of `change-verdict`, and the note says it. |
| `continue` | True when the note was written. The flow runs this step for every set that got `go` (CR5), so a failed gate writes a "could not check" note. The exit code is `0` when `continue` is true and `1` otherwise. |
| Changes | Nothing. |
| Permissions | None. |
| Time limit | None of its own. It does no I/O apart from its input. The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/change-note/test_change_note.py`. Each case in `cases.json` holds an input (or a base case with edits) and what the note must say. It plants 51 defects, one at a time, and fails when the case that names a defect does not catch it. |

## Lesson

A note is read by a person who wants one word and the numbers behind it. Two things go wrong when a model writes the whole note.

- **The model can contradict the check.** Its text may say that nothing moved while the check says `regression`. The verdict line is written from the output of `change-verdict` and the agent's text is never read for it. The text goes below, in its own section. (Open question 5 of #147: no word filter in Level 1. The fixed verdict leads the note.)
- **The model can invent a number.** The text is kept only when `number-check` said `ok` or `empty`, let the run continue and listed no number as missing, the test `investigation-report` uses. Otherwise the note holds a fixed text that lists the numbers that are not in the data, and the proposed fix is dropped with the text.

## Input

| Field | Required | Meaning |
|---|---|---|
| `server`, `as_of` | Yes | Text. `as_of` is shown as it is. Both must be the ones `change-verdict` ran with (`verdict.page.server` and `verdict.page.as_of`): a note for another server, another change or another run time is a `precondition`. `as_of` is compared as a moment, so `+00:00`, a fraction or `Z` of the same time all match. |
| `set` | Yes | `change_key`, `source`, `change_time`, `state`, `rows` and `windows`, as `change-candidates` wrote them. |
| `gates` | For a `ready` set of source `server_config` | `baseline` and `current_confirm`, each with `status` and `continue`. `null` for a `too_old` or `cannot_place` set, where no gate ran. They must be the gates that `change-verdict` read (`verdict.page.gates`), or the input is a `precondition`: a note must not say "Gate baseline: ok." under a verdict that said the baseline gate failed. |
| `verdict` | Yes | The output of `change-verdict`. Its `status` must be `ok`, and `verdict` must be the one that `rule` gives. A verdict that did not run is a `precondition`: there is nothing to write. It reads `verdict`, `rule`, `continue`, `reasons`, `per_metric`, `restart`, `listed` and `page` (`server`, `as_of`, `change_key` and `gates`, to tie the note to the verdict). The set's `change_key` must be the verdict's. |
| `investigation` | No | The output of `investigation-step` as it is, or `null` when the step did not run (a `when` skipped it, or the runner gave no output). The note reads `status`, `result` (`summary`, `proposed_fix` and `could_not_check`) and `tool_data`. No agent ran, and the note says so, when it is `null` and when `result` has no `summary` text (a summary of blank space is none). A blank summary with a status word other than `ok` (`empty`, `unavailable`, `not_collected`, `precondition` or `error`) is an investigation that did not finish: the note says so, with the status, and names the parts it could not read. `investigation-step` never writes `empty`, but it is a status word, so the note reads it the same way. `proposed_fix` of the note is `result.proposed_fix.what`, or `null` when the write-up has none. An answer with status `error` and a summary keeps the summary and is not kept as the explanation. An investigation with summary text for a verdict that said no agent (`continue` false) is a `precondition`, and so is a blank summary with a status word other than `ok`. A blank summary with status `ok` under that verdict is no answer, and the note says no explanation was asked for. A blank summary with a status that is no status word (`null`, a number or another text), and a `result` with no `summary` key, are read like a blank summary with status `ok`: no answer. The old `agent` input, in which an engine built these rules itself, is gone: no step outside change review took it. |
| `number_check` | No | The output of `number-check` as it is (`status`, `continue` and `unsupported`), or `null` when the check did not run, because the investigation did not continue or `morning-check-check-input` gave no input for it. |

## What a note says

The note is Markdown. The lines come in this order. Each rule has a case and a plant. Text that the collected data or the agent wrote never renders as Markdown: the server name is in a code span (one line, so a line feed in a name cannot move the verdict line off the third line, with each control or format character, a NUL or a bidi mark, turned into a space and the text cut to 400 characters), and the reasons of the verdict, the change block (key, times, windows and rows), the metric lines, the names of what was not judged, the agent's text and the proposed fix are each in a fenced block whose fence is longer than any run of backticks inside it. The `.json` data holds the text as it came.

1. **Scope** (CR1), the second line, on every note: only `server_config` changes are judged, until PerformanceMonitor adds `previous_capture_time` to trace flag rows and captures database settings on a schedule.
2. **The verdict line**, `Verdict: <verdict>`, the third line, from `change-verdict` only. Then `Why:` with the reasons of the verdict. For a restart they say "The server restarted in the window."
3. **The change**: the key, the run time, `T` (the change time), `P` (the previous capture times of the rows, each written like `T` with a `Z`, because Lite writes them with no offset, earliest first by the moment and not by the text, or "none, so the change cannot be placed"), the three windows and each row, as the read gave them.
4. **Each metric** of `per_metric`, judged or not: the decision, the baseline, current and confirm medians in ms per second (a median that was not read says "not read"), the change, and the reasons of the check as they are. Numbers are written as `change-significance` writes them in its reasons: thousands separators and at most three decimals. A metric that was not judged says its status and its reasons. A `could not check` note for a restart still lists the medians. Then `Also watch:` for a `could not check` that saw a `watch`, and `Improved:` for a `no effect`.
5. **Both gates**, one line each. A set that was not placed says the gates did not run.
6. **What was not judged**: CPU on every note (no `percent` unit in the check, CR1), and each metric that `change-samples` did not pass to the check.
7. **The start time**, for a `ready` set only, when it was not read: a restart is then judged only from the rows (a setting that is not dynamic, or that says it needs a restart). A set that was not placed has no such line.
8. **The explanation**: the agent's text when the investigation's `status` is `ok` and the number check passed, with the proposed fix on its own line marked "for a person, not run". Otherwise a fixed text: for any investigation status but `ok`, "The explanation was not kept: the investigation did not finish (status ...)." and, when `could_not_check` lists parts, "These parts were not read: ..." (at most 10, each with its tool status; a part is named only when it is a tool that the investigation called, and any other name is shown as "a part the agent named", as `investigation-report` does), no proposed fix; for an `ok` investigation "the number check did not run", or "the number check failed" with the numbers that are not in the data (at most 20). When the verdict asked for no agent: "No explanation was asked for: the data of this change cannot be trusted." When an agent was due and gave nothing: "No explanation was written: the agent step gave no answer."

## What a note does not say

- It does not take a word of the verdict from the agent. The agent's text can say that nothing moved under a `regression` verdict, and the note keeps both, with the verdict first.
- It does not say that a change caused a movement. It lists the numbers and the decisions.
- It does not say that a `could not check` change is fine. Nothing in a note reads as a clean result unless the verdict is `no effect`.
- It does not say a thing about CPU, apart from "not judged".
- It writes no file and calls no tool. Nothing is written to Lite: no Lite tool takes a change note.

## Use

```
python components/change-note/change_note.py note-input.json
```

The input is read from the named file, or from standard input, as bytes in UTF-8 or UTF-16 with a byte order mark. The output is ASCII on every host. The cases in `cases.json` are the examples, from the `lab-f` regression note through the failed gate, the restart, too few samples, an invented number and an input that is not the shape.
