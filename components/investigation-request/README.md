# investigation-request

Two fixed steps for the on-call flow: `pick` takes the oldest open investigation request from Lite's list, and `to-finding` turns the claim of that request into the input of `investigation-step` and the page that `number-check` reads, both from one cut of the brief.

| Field | Value |
|---|---|
| Kind | Fixed step. It runs the same code on every run, reads JSON and makes no call. |
| Input | One JSON document on standard input, or the path of a JSON file as the second argument. `pick` reads `list` and `families`. `to-finding` reads `claim` and, if the workflow supplies it, `max_brief_bytes`. "Input" below lists the fields. A field that a step does not read is a `precondition`. |
| Output | One JSON document on standard output. `pick`: `status`, `request` (the row of the list that was picked, or null) and `reasons`. `to-finding`: `status`, `finding` (the input of `investigation-step`, or null), `page` (the data for `number-check`, or null), `cut`, `omitted` and `reasons`. The exit code is `0` for `ok` and `empty` and `1` for any other status. |
| Status words | `ok`: a request was picked, or a finding was made. `empty`: there is nothing to work on, which is an answer and not a failure: Lite lists no request, no open request is of the config's families, or the claim answered `already_claimed`, `not_open` or `not_found`. `precondition`: the input is not valid, or an answer of Lite is not one that this step may work from (see "What counts as an answer"). `error`: the step itself failed, with exit code `1`. The step never returns `unavailable` or `not_collected`. |
| Changes | Nothing. The step reads its input and writes its output. The claim itself is a call of the workflow (`claim_investigation_request`, made by a fixed step and never by the agent), not of this step. |
| Permissions | None. The step holds no token and makes no call. |
| Time limit | None. The step is a pure function of its input and reads no clock: the window of the finding comes from the time that the brief was composed. |
| Test | `python components/investigation-request/test_request.py`. It runs every case in `cases/`, checks the cut with briefs built in code, and plants 43 defects one at a time. Each planted defect must fail a check. |

## Lesson

An agent that is told "something fired" finds its own way to the data. Nothing in that pick says which request it worked, so two polls take the same one, or the newest one is worked and the oldest expires. So a fixed step picks the request: the oldest open one of the families that the config allows, and never one of another state. A list that Lite could not read (`unavailable`, `error`, `invalid`) is not an empty queue, and the step says so, because "no request" on a failed read is the quiet way for an on-call flow to do nothing while an alert is open.

The brief of a claim holds text that an agent wrote earlier. An earlier report is unchecked: it can hold a number that was never read from a tool, and the number check would count that number as data if the page held it. So the cut keeps what Lite measured (`request`, `alerts`, `findings`, `hints`) and drops the rest, and the agent and the number check get the same cut, so what the agent was told and what the check accepts cannot differ.

## Input

`pick`:

| Field | Required | Meaning |
|---|---|---|
| `list` | Yes | The answer of `list_investigation_requests`, as Lite wrote it. |
| `families` | Yes | The families that a run may work, a list with at least one of `blocking`, `query_performance`, `resources`, `availability`, `jobs`, `self_monitor` and `other`. A name outside this list is a `precondition`: it would match nothing, and every poll would end as "no request". |

`to-finding`:

| Field | Required | Meaning |
|---|---|---|
| `claim` | Yes | The answer of `claim_investigation_request`, as Lite wrote it. |
| `max_brief_bytes` | No | The most bytes that the cut brief may hold, as compact JSON in UTF-8, a whole number of at least 1. The default is 8192. `engines/oncall/config.json` carries it as `max_brief_bytes`. |

Any other field is a `precondition`.

## What counts as an answer

The field names are the ones that Lite's answers carry (`PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs` for a request row, `Lite/Mcp/McpInvestigationTools.cs` for the two answers, `PerformanceMonitor.Common/Investigations/InvestigationBriefComposer.cs` for the brief).

**List answer.** `status` is `ok` or `empty`. `empty` gives `empty`. `ok` has `requests`, a list of rows, each with `request_id`, `family`, `state` and `opened_at` (a time with a UTC offset, which Lite writes with seven fractional digits and `Z`) and other fields that the step passes through. Any other status (`unavailable`, `error`, `invalid`, no `status` key) is a `precondition` whatever else the answer holds, and no request is picked. `requests` that is not a list, a row that is not an object, and a row of the right state and family with no `request_id` or an `opened_at` that is not a time with an offset are a `precondition` too, because a request that cannot be put in order or claimed must not be skipped without a word.

**Claim answer.** `status` is `claimed` and the answer has `request_id` and `brief`. `already_claimed`, `not_open` and `not_found` give `empty` with no finding: someone else holds the request, or it is gone. `renewed`, `error`, `invalid`, `unsupported_format`, `journal_capped`, a status the step does not know and no status at all give `precondition` with no finding. A `claimed` answer with no `brief`, or whose brief has no `request.server` or no `composed_at`, or a kept section that is not a list, is a `precondition`.

## Output

### `pick`

| Field | Meaning |
|---|---|
| `status` | `ok`, `empty` or `precondition`. |
| `request` | The row of the oldest open request of the families, as Lite listed it, with `request_id` for the claim. Null unless the status is `ok`. |
| `reasons` | Lines for a person: what was picked and out of how many, what was skipped and why, and a note when the list was `truncated`. |

The oldest is the smallest `opened_at`. Two requests with the same `opened_at` are ordered by `request_id`, so the same list always gives the same pick, whatever the order of its rows. Lite lists the newest first and drops the oldest past its `limit`, so a list with `truncated` true may hold no older request than the one picked. The step still picks and says so in `reasons`. The workflow asks for the `limit` that suits its route limits (at most 100).

A workflow with one family calls `list_investigation_requests` with `state` set to `open` and `family` set to that family. A workflow with several families leaves `family` out, so that one list holds them all, and the families of the config do the filtering here.

### `to-finding`

| Field | Meaning |
|---|---|
| `status` | `ok`, `empty` or `precondition`. |
| `finding` | `{"finding": {...}}`, the input of `investigation-step`, with `id` (the `request_id` of the claim), `kind`, `source` (always `alert`), `server` (`brief.request.server`), `display_name` (`brief.request.display_name`, or null), `window_start`, `window_end` and `detail`. Null unless the status is `ok`. |
| `page` | The cut brief as an object: the data for `number-check`. Null unless the status is `ok`. |
| `cut` | `true` when the brief was over `max_brief_bytes` and items were dropped. Dropping a section that is not kept (below) is not a cut. |
| `omitted` | For a cut, how many items of `hints`, `findings` and `alerts` were dropped. `{}` when `cut` is false. |
| `reasons` | Lines for a person. |

`kind` is `deadlock` when `brief.request.first_metric` is `Deadlocks Detected` and `blocking` for every other metric.

The window ends at `brief.composed_at`, the time that Lite composed the brief, which is the claim time, and starts one hour before it. Both are written in UTC to the second. The step reads no clock.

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
  "list": {
    "status": "ok",
    "requests_returned": 2,
    "truncated": false,
    "requests": [
      {"request_id": "a0000000-0000-0000-0000-000000000002", "server_name": "test-server-1", "family": "blocking", "state": "open", "opened_at": "2026-01-15T10:15:00.0000000Z"},
      {"request_id": "a0000000-0000-0000-0000-000000000001", "server_name": "test-server-1", "family": "blocking", "state": "claimed", "opened_at": "2026-01-15T10:00:00.0000000Z"}
    ]
  },
  "families": ["blocking"]
}
```

The step picks the row of `a0000000-0000-0000-0000-000000000002` and skips the claimed one:

```json
{
  "status": "ok",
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
