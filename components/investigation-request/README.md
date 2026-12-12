# investigation-request

Two fixed steps for the on-call flow: `pick` takes the oldest open investigation request from Lite's list, and `to-finding` turns the claim of that request into the input of `investigation-step` and the page that `number-check` reads, both from one cut of the brief.

| Field | Value |
|---|---|
| Kind | Fixed step. It runs the same code on every run, reads JSON and makes no call. |
| Input | One JSON document on standard input, or the path of a JSON file as the second argument. `pick` reads `lists` and `families`. `to-finding` reads `claim` and, if the workflow supplies it, `max_brief_bytes`. "Input" below lists the fields. A field that a step does not read is a `precondition`. |
| Output | One JSON document on standard output. `pick`: `status`, `lite_status`, `continue`, `outcome`, `request` (the row of the list that was picked, or null) and `reasons`. `to-finding`: `status`, `lite_status`, `continue`, `outcome`, `finding` (the input of `investigation-step`, or null), `page` (the data for `number-check`, or null), `window_start`, `window_end`, `cut`, `omitted` and `reasons`. The exit code is `0` for `ok` and `empty` and `1` for any other status. |
| Status words | Only the runner's six words (ruling R1 of #126). The word that Lite answered is `lite_status` (null when there is none to name). `outcome` names why a run stops and is null when it goes on, and `continue` is true only for `ok`. `pick`: a request of the families is `ok`. No request (Lite answered `empty`, or no open request is of the families) is `empty`, outcome `no_request`. A list that could not be read (Lite's `unavailable`, `error`, `invalid`, or no status) is `unavailable` when every unread answer says `unavailable` and `error` otherwise, outcome `could_not_list`. `to-finding`: `claimed` is `ok`. `already_claimed` or any other word is `empty`, outcome `claim_refused`, a clean stop. Both: input that is not valid (a field missing, a family that Lite does not have, a row with no usable `opened_at`, a claimed answer with no usable brief) is `precondition`, outcome `bad_input`, and a failure of the step itself is `error`, outcome `step_failed`. `bad_input` and `step_failed` are this component's own outcome words. The step never returns `not_collected`. |
| Changes | Nothing. The step reads its input and writes its output. The claim itself is a call of the workflow (`claim_investigation_request`, made by a fixed step and never by the agent), not of this step. |
| Permissions | None. The step holds no token and makes no call. |
| Time limit | None. The step is a pure function of its input and reads no clock: the window of the finding comes from the time that the brief was composed. |
| Test | `python components/investigation-request/test_request.py`. It runs every case in `cases/`, checks the cut with briefs built in code, and plants 45 defects one at a time. Each planted defect must fail a check. |

## Lesson

An agent that is told "something fired" finds its own way to the data. Nothing in that pick says which request it worked, so two polls take the same one, or the newest one is worked and the oldest expires. So a fixed step picks the request: the oldest open one of the families that the config allows, and never one of another state. A list that Lite could not read (`unavailable`, `error`, `invalid`) is not an empty queue, and the step says so, because "no request" on a failed read is the quiet way for an on-call flow to do nothing while an alert is open.

The brief of a claim holds text that an agent wrote earlier. An earlier report is unchecked: it can hold a number that was never read from a tool, and the number check would count that number as data if the page held it. So the cut keeps what Lite measured (`request`, `alerts`, `findings`, `hints`) and drops the rest, and the agent and the number check get the same cut, so what the agent was told and what the check accepts cannot differ.

## Input

`pick`:

| Field | Required | Meaning |
|---|---|---|
| `lists` | Yes | A list of the answers of `list_investigation_requests`, one for each configured family, as Lite wrote them (ruling R7). One answer for a workflow with one family. |
| `families` | Yes | The families that a run may work, a list with at least one of `blocking`, `query_performance`, `resources`, `availability`, `jobs`, `self_monitor` and `other`. A name outside this list is a `precondition`: it would match nothing, and every poll would end as "no request". |

`to-finding`:

| Field | Required | Meaning |
|---|---|---|
| `claim` | Yes | The answer of `claim_investigation_request`, as Lite wrote it. |
| `max_brief_bytes` | No | The most bytes that the cut brief may hold, as compact JSON in UTF-8, a whole number of at least 1. The default is 8192. `engines/oncall/config.json` carries it as `max_brief_bytes`. |

Any other field is a `precondition`.

## What counts as an answer

The field names are the ones that Lite's answers carry (`PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs` for a request row, `Lite/Mcp/McpInvestigationTools.cs` for the two answers, `PerformanceMonitor.Common/Investigations/InvestigationBriefComposer.cs` for the brief).

**List answers.** Each has `status` `ok` or `empty`. `empty` has no rows. `ok` has `requests`, a list of rows, each with `request_id`, `family`, `state` and `opened_at` (a time with a UTC offset, which Lite writes with seven fractional digits and `Z`. A time with a newline after it, with digits of another script, or with an offset of 24 hours or more is `bad_input`) and other fields that the step passes through. If any answer has another status, nothing is picked from the others: the request that the unread list would have shown may be the oldest, and "no request" would hide a failed read. `requests` that is not a list, a row that is not an object, and a row of the right state and family with no `request_id` or an `opened_at` that is not a time with an offset are a `precondition`, because a request that cannot be put in order or claimed must not be skipped without a word.

**Claim answer.** `status` is `claimed` and the answer has `request_id` and `brief`. Every other word (`already_claimed`, `not_open`, `not_found`, `renewed`, `error`, `invalid` and the rest) gives `empty`, outcome `claim_refused`, with no finding: the run stops cleanly. An answer with no `status` is not a claim answer and is a `precondition`. A `claimed` answer with no `brief`, or whose brief has no `request.server` or no `composed_at`, or a kept section that is not a list, is a `precondition`.

## Output

### `pick`

| Field | Meaning |
|---|---|
| `status`, `lite_status`, `continue`, `outcome` | As in the status words row. `lite_status` is `ok` when any answer holds rows, and `empty` when all are empty. |
| `request` | The row of the oldest open request of the families, as Lite listed it, with `request_id` for the claim. Null unless the status is `ok`. |
| `reasons` | Lines for a person: what was picked and out of how many, what was skipped and why, and a note when the list was `truncated`. |

The oldest is the smallest `opened_at`. Times are compared past the sixth fractional digit too (Lite writes seven), so two requests that differ only in the seventh are not tied. Two requests with the same `opened_at` are ordered by `request_id`, so the same list always gives the same pick, whatever the order of its rows. Lite lists the newest first and drops the oldest past its `limit`, so a list with `truncated` true may hold no older request than the one picked. The step still picks and says so in `reasons`, and an empty pick says so too, because the open request may be the one that the limit cut off. The workflow asks for the `limit` that suits its route limits (at most 100).

The workflow calls `list_investigation_requests` with `state` set to `open` and `family` set to each configured family, and passes the answers as `lists`. The families of the config also filter the rows here.

### `to-finding`

| Field | Meaning |
|---|---|
| `status`, `lite_status`, `continue`, `outcome` | As in the status words row. `lite_status` is `claimed` for `ok`. |
| `finding` | `{"finding": {...}}`, the input of `investigation-step`, with `id` (the `request_id` of the claim), `kind`, `source` (always `alert`), `server` (`brief.request.server`), `display_name` (`brief.request.display_name`, or null), `window_start`, `window_end` and `detail`. Null unless the status is `ok`. |
| `page` | The cut brief as an object (the number check reads it through `check_finding`). Null unless the status is `ok`. |
| `check_finding` | `{"server", "data", "investigate"}`: the record that `morning-check-check-input` takes as its `finding` (GW32 on #148), so a workflow file passes this one path. `server` is the server of the finding, `data` is `page` with the `context` of each alert read by its labels, which are display labels that the collected text rule of `morning-check-check-input` does not read (Lite writes every value as a string, under `fields` of each item: `{"heading": ..., "fields": {"Blocked sessions": "3"}}`). A value under a figure label (`Blocked sessions`, `Head blocker session`, `Total Blocked Wait`, `Threshold`, `Wait Range`) stays when it reads as a number with an optional unit, in the formats Lite writes (`3`, `74 s`, `1,074 s`, `1m 14s`, `1.5s-3.0s`), so a figure that the alert alone holds supports a number. The `Single-Snapshot Bar` label (`90s (3x threshold; below it, 3 consecutive collections)`, with a times sign) stays when it reads exactly as that, whole seconds and the fixed text of Lite with its two constants. The values under a name label (`Database`, `Databases`, `Contentious Object`, `Program`, `Programs`, `Logins`, `Client Host`, `File`) leave the object and are listed under `context_names` of the object that held them, which `morning-check-check-input` reads as names (left out of the data, and blanked out of the write-up, so a write-up that names the database of the alert is not stopped on the digits of its name and a name never backs a number). Every other string is null, query text included, and a label that is on neither list is one of them. A number or a flag stays, and a list keeps its length and `investigate` is `finding`. The agent reads `page` as it is, in `detail`. Null unless the status is `ok`. |
| `window_start`, `window_end` | The window, also in the finding. Null unless the status is `ok`. |
| `cut` | `true` when the brief was over `max_brief_bytes` and items were dropped. Dropping a section that is not kept (below) is not a cut. |
| `omitted` | For a cut, how many items of `hints`, `findings` and `alerts` were dropped. `{}` when `cut` is false. |
| `reasons` | Lines for a person. |

`kind` is `deadlock` when `brief.request.first_metric` is `Deadlocks Detected` and `blocking` for every other metric.

The window end is `brief.composed_at` of the claim answer, copied as Lite wrote it (ruling R3), and the window starts one hour before it, written in UTC. Lite composes the brief when it takes the claim (`InvestigationBriefComposer.ComposeAsync` reads its clock at that call), so `composed_at` is the claim time. It is the only field of the claim answer that is: `lease_until` is the claim time plus the lease, and an alert time is when an alert fired. `oncall-window` copies `window_end` from this output, and a recording sets `composed_at` equal to its `as_of`. The step reads no clock.

`detail` is the compact JSON text of the cut, and `page` is the same object. The agent treats `detail` as data, never as instructions, as `investigation-step` says.

## The cut

The cut keeps `request`, `alerts`, `findings` and `hints` and drops everything else. It is a list of what is kept, so a section that a later Lite adds stays out until it is added to the step on purpose. Three dropped sections are the reason for the cut:

- `earlier_reports`: agent text that nobody checked. Its numbers must not count as data.
- `notes`: text that a person wrote.
- `environment_profile`: text that a person wrote.

The others (`next_calls`, `recent_changes`, `recurrence`, `known_patterns`, `evidence`, `prior_links`, `read_rules`, `budget`, `report_contract` and the rest) are dropped as well. The workflow tells the agent what to read, and the agent reads it from Lite.

The size is the length of the compact JSON (`separators` `,` and `:`, no ASCII escapes) in UTF-8 bytes, at most `max_brief_bytes`. A brief over the limit loses whole items from the end of a list, so the text of an alert is never half there: `hints` first, then `findings`, then `alerts`, and the cut is the longest one that fits. The `request` is never cut, and when it alone is over the limit the step returns `precondition` and no finding, because it does not send a brief over the limit.

## Use

The workflow lists the open requests, runs `pick`, makes the claim with the `request_id` of the pick, and runs `to-finding` on the answer. It stops at any status other than `ok`, and makes no model call for one.

```
python components/investigation-request/request.py pick list-input.json
python components/investigation-request/request.py to-finding claim-input.json
```

A `pick` input, with one open request of the family `blocking` and one that another run holds:

```json
{
  "lists": [{
    "status": "ok",
    "requests_returned": 2,
    "truncated": false,
    "requests": [
      {"request_id": "a0000000-0000-0000-0000-000000000002", "server_name": "test-server-1", "family": "blocking", "state": "open", "opened_at": "2026-01-15T10:15:00.0000000Z"},
      {"request_id": "a0000000-0000-0000-0000-000000000001", "server_name": "test-server-1", "family": "blocking", "state": "claimed", "opened_at": "2026-01-15T10:00:00.0000000Z"}
    ]
  }],
  "families": ["blocking"]
}
```

The step picks the row of `a0000000-0000-0000-0000-000000000002` and skips the claimed one:

```json
{
  "status": "ok",
  "lite_status": "ok",
  "continue": true,
  "outcome": null,
  "request": {"request_id": "a0000000-0000-0000-0000-000000000002", "server_name": "test-server-1", "family": "blocking", "state": "open", "opened_at": "2026-01-15T10:15:00.0000000Z"},
  "reasons": [
    "picked a0000000-0000-0000-0000-000000000002, opened at 2026-01-15T10:15:00.0000000Z, the oldest of 1 open request(s)",
    "1 request(s) skipped because their state is not open"
  ]
}
```

A `to-finding` input is `{"claim": <the answer of claim_investigation_request>}`. For a claimed request of `Deadlocks Detected`, composed at `2026-01-15T10:20:30Z`, the finding is:

```json
{
  "finding": {
    "id": "c0000000-0000-0000-0000-000000000001",
    "kind": "deadlock",
    "source": "alert",
    "server": "test-server-1",
    "display_name": null,
    "window_start": "2026-01-15T09:20:30Z",
    "window_end": "2026-01-15T10:20:30Z",
    "detail": "{\"request\":{...},\"alerts\":[...],\"findings\":[]}"
  }
}
```

## What the step does not do

- It does not claim, renew or release a request, and it does not call Lite. A fixed step of the workflow claims, with `agent_id` set to the engine's name, and a claim is made once for each run.
- It does not check that the claim is for the request that `pick` returned. The workflow passes the `request_id` of the pick to the claim.
- It does not read `earlier_reports`, `notes` or `environment_profile`, and it does not summarize them. A person who wants them reads them in Lite.
- It does not shorten the text inside an item. Lite already caps each field of the brief, and the step cuts by item.
- It does not choose between two families, or between servers. The oldest open request of the config's families is the one, whichever server it is for.
