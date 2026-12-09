# finding-history

Compares today's findings with the history of earlier runs. The report leads with what is new or back, and a missing item counts as resolved only when today's read of its source was clean.

| Field | Value |
|---|---|
| Kind | Fixed step. |
| Input | One JSON object: `workflow`, `run_key`, `checked_at`, `sources` (the status of today's read of each source), `findings` (today's items), `history` (what this step returned last time, or `null` for the first run), and `retired` if a source is no longer read. See "Input". |
| Output | One JSON object: `status`, `complete`, `reasons`, `report`, `new`, `back`, `not_checked`, `chronic`, `resolved`, `retired`, and the new `history` for the caller to store. See "Output". |
| Status words | `ok` when the step compared today with the history and wrote a new history. `empty` when it did that, every source read cleanly, and the report lists nothing. `unavailable` when no source in `sources` was read cleanly, so nothing could be compared, and `not_collected` when every read was `not_collected`. The new history still comes back with these two. `precondition` when the input is not valid, the history belongs to another workflow, or the run key is older than the newest run in the history. `error` when the step itself failed. Each reader's own status shows up in `reasons` and in `not_checked`. |
| Changes | Nothing. It returns the new history, and the caller stores it. The key that makes a second run safe is `run_key`: a second run with the same run key starts again from the history as it was before that run, so it gives the same output and the same history. |
| Permissions | None. It reads only its JSON input. The caller needs write access to wherever it stores the history. |
| Time limit | None needed. It does no I/O apart from reading its input. The engine's step limit applies, and the engine must treat a timeout as a failed step. |
| Test | `python components/finding-history/test_finding_history.py`. It catches a history that calls an item resolved when its source was not read, a morning on which no reader worked that says `ok`, and a rerun that makes items look older or counts them twice. Each of the 63 files in `test-data/` holds an input and the parts of the output it must get, always with the exact reasons and the exact report. Every case runs again with the time parsing of Python 3.10. One test runs a naive history (yesterday's set minus today's set) over the same files and asserts that it fails them. Another plants 75 known defects, one at a time, and fails if any defect passes every check. |

## Lesson

A morning check runs every day and reports what it found. Two failures show up in practice.

First, an item drops out of today's results because its reader failed, timed out, lost permission, or was not collecting. The report says "resolved", or it stops mentioning the item. But the item did not go away. Nobody looked. A missing item is resolved only when today's read of its source was a clean, complete read.

Second, people stop reading a report that repeats the same chronic items every day. A new item gets buried among them. So the report must lead with what is new or back, and show each chronic item with its age.

Two smaller failures come with these:

- A rerun of the same morning run must not make a new item look two days old, or count anything twice.
- A fingerprint that holds a changing number or a time makes every chronic item look new each day. See "Fingerprints".

## Input

```json
{
  "workflow": "morning-check",
  "run_key": "morning-check:2026-01-14",
  "checked_at": "2026-01-14T07:05:00Z",
  "sources": {
    "blocking": {"status": "ok"},
    "deadlocks": {"status": "unavailable"}
  },
  "findings": [
    {"fingerprint": "blocking|blocked_by|dbo.posts", "source": "blocking", "title": "Sessions blocked on dbo.Posts", "detail": {"blocked_sessions": 6, "longest_wait_seconds": 48}}
  ],
  "history": null,
  "retired": []
}
```

| Field | Meaning |
|---|---|
| `workflow` | The name of the workflow that owns the history. |
| `run_key` | The key of this run, such as `morning-check:2026-01-14`. A rerun of the same run uses the same key. |
| `checked_at` | When this run read its sources, in ISO 8601 with a time zone, such as `2026-01-14T07:05:00Z`. See "Times". |
| `sources` | An object that maps each source that this run read to the status of today's read: `ok`, `empty`, `unavailable`, `not_collected`, `precondition` or `error`. List every source, including the ones that failed. A source name is one read of one instance. See "Building the input". |
| `findings` | Today's items. Each one needs `fingerprint`, `source` and `title`. Other fields, such as `detail`, pass through to the output. Give `[]` when today found nothing. |
| `history` | The `history` that this step returned last time. Give `null` only for the first run. The field is required, because a missing history would make every open item look new. |
| `retired` | Optional. The sources that the workflow no longer reads. See "Retiring a source". |

The input is read from the file named as the only argument, or from standard input. A second argument is refused with `precondition`. UTF-8, with or without a byte order mark, and UTF-16 with a byte order mark, in either byte order, all work. `NaN` and `Infinity` are not JSON, and many readers refuse them. So the step refuses them with `precondition`, and also a number too large for a float, such as `1e400`, and arrays or objects nested more than 100 levels deep. The limit is the same on every Python version, so a deep nest gets the same result everywhere. Input that cannot be opened, such as a missing file or a folder, is `precondition` too.

### Times

A time needs a time zone: `Z` or an offset such as `+05:00`. A time with no zone is refused, because it reads as UTC on one computer and as local time on another. The date and the time can have `T` or a space between them. Spaces around a time are ignored. The digits are ASCII `0` to `9` only, as a reader in another language takes them, so a time in the digits of another script, such as Arabic-Indic, is refused. A time can have any number of fraction digits, as `datetime2(7)` and .NET write seven, and the step keeps six. An offset with minutes above 59 is refused. So is a time that is out of range in UTC, such as midnight on 1 January of year 1 at `+05:00`. The step reads times with its own pattern, never with `datetime.fromisoformat`, so it reads the same forms on Python 3.10 and later.

### Building the input

Give each read its own source name. When a workflow reads the same thing on more than one instance, put the instance in the name, such as `node1/blocking` and `node2/blocking`. With one shared name, a clean read on one instance would resolve the items of the other. Build each fingerprint from that name, so the fingerprint holds the instance too.

For each read:

- A read that could not check gives its source the status of that read, such as `unavailable`.
- A read that found nothing gives `empty`. Give `empty` only when a check proves that the source had data to look at. A reader that ran its query and got no rows has not proved that.
- A read that found items gives `ok`, and one finding for each item, with `fingerprint(name, kind, object_name)`.

The case `test-data/two-instances-one-read-fails.json` shows two instances.

Source names are compared with their letter case folded, as the source part of a fingerprint is, so a server that is renamed only in letter case keeps its items: today's read of `Lab-A/deadlock` checks the open items of `lab-a/deadlock` (case `source-renamed-in-case.json`), and a name in `retired` matches in any case (case `retired-source-in-another-case.json`). Two names in `sources` that differ only in letter case are refused as a precondition, because they are one source and one read cannot have two statuses (case `sources-differing-only-in-case.json`).

## Output

| Field | Meaning |
|---|---|
| `status` | See the table at the top. A workflow reports "clean" only on `empty`. |
| `complete` | `true` only when every source that this run needed was read cleanly. See "Sources and complete". |
| `reasons` | One line for each source that was not read cleanly, each retired name that matches nothing, each finding that came from a source that was not read cleanly, each repeated finding, and each fingerprint warning. For `precondition`, one line for each problem in the input. At most 50 lines are listed, and one more line gives the number of the rest. |
| `report` | The report as lines, in reading order: new, back, not checked, chronic, resolved, then retired. It is a list, so the order survives any engine. |
| `new` | Items that the history did not have. |
| `back` | Items that were resolved and are seen again. `was_resolved_at` says when they were resolved. |
| `not_checked` | Items that were open, are missing today, and whose source was not read cleanly. They stay open. Their `last_seen` does not move. `source_status` is the status of today's read, or `null` when today did not read the source at all. |
| `chronic` | Items that were open and are seen again. The youngest comes first. |
| `resolved` | Items that were open, are missing today, and whose source was read cleanly. |
| `retired` | Open items of a source in `retired`. They leave the history without a check. |
| `history` | The new history. Store it whenever it is not `null`, whatever the exit code, and pass it in next time. It is `null` only for `precondition` and `error`, so a caller never overwrites a good history with nothing. |

Each item carries `fingerprint`, `source`, `title`, `first_seen`, `open_since`, `last_seen`, `runs_seen` and `days_open`. Items seen today also carry `finding`, today's finding as it came in. `days_open` counts calendar days in UTC from `open_since`. So an item seen at 23:50 and again at 00:10 the next day is open 1 day.

The output is JSON in ASCII, so a host whose code page is not UTF-8 can write it. A title such as `blocked → x` comes out as `blocked \u2192 x`, which every JSON reader decodes.

The exit code is `0` for `ok` and `empty`, and `1` for everything else. Exit code `0` means "the step compared today with the history, and the run goes on". It does not mean "a clean morning". The exit code only tells the engine whether the run goes on. It does not decide whether to store the history: store `history` whenever it is not `null`, on exit code `1` too. On `unavailable` and `not_collected` the new history keeps every open item open and holds today's run record, which names the reads that failed, so storing it is safe.

## Rules

### Resolved only on a clean read

An open item that is missing today is resolved only when today's read of its source was `ok` or `empty`. For any other status, or when the source is not in `sources`, the item is not checked. It stays open, and its `last_seen` stays at the last run that saw it.

A finding from a source whose read was not `ok` still counts as seen, because it was seen. The reasons say so. A source that said `empty` and still sent findings contradicts itself, so it does not count as a clean read.

When one fingerprint comes more than once, it counts once, and a reason says so. Each finding still counts for its own source: a source that said `empty` and sent a repeat still contradicts itself. When the repeats come from more than one source, the item goes to the source first in name order. So the order of the findings never changes the result.

### Reruns and the run key

The history keeps a copy of itself as it was before the last run, in `before_last_run`. When `run_key` is the key of the last run, the step starts again from that copy. So a rerun with the same input gives the same output and the same history. A rerun with other findings replaces the first try: the later try wins.

Only the newest run can run again. A run key that is in the history but is not the newest is refused, and so is a `checked_at` earlier than the newest run. Replaying an old run would rewrite the results of the runs after it. A `checked_at` equal to the newest run is not earlier, so that run goes ahead.

A run with a wrong `checked_at`, such as a wrong year, blocks every later run, because each later time is earlier than it. The reason names that run and its time. To fix it, run its run key again with the right time. The rerun starts from the history before that run, so the wrong time is gone.

Each item keeps `seen_in`, the run keys it was seen in. A key is held once, never counted, so nothing doubles. `runs_seen` is the length of `seen_in`.

### Limits

| Limit | Value | What it means |
|---|---|---|
| Run keys per item | 30 | `runs_seen` stops at 30, and the report says "30 or more". `first_seen` and `days_open` still give the real age. |
| Runs in the history | 30 | The step uses the newest run. The rest are a short record. |
| Resolved items | 30 days | A resolved item stays in the history for 30 days after `resolved_at`, so it can come back as `back`. After that it is forgotten, and if it shows up again, it is `new` with a new `first_seen`. |

The history also holds `before_last_run`, so it is about twice the size of one run's items.

### Sources and complete

`complete` is `false`, with a reason for each source, when any of these is true:

- A source in `sources` was not read cleanly.
- A source that the last run read, or that has open items, is missing from today's `sources`, and it is not in `retired`. A source that stops being read without a word looks the same as a quiet source.
- A finding came from a source that is not in `sources`.

`sources` must name at least one source. With no sources, nothing was read, and "every read was clean" would be true of nothing.

Rule 3 in `CONTRIBUTING.md` says that the status word says whether a component could do its job. The job of this step is to compare today with the history and keep the history right.

- When some reads were clean and some were not, the step did its job. It compared the clean reads, and it kept the items of the other reads open as not checked. The status is `ok` with `complete` false. The reasons name each read that was not clean.
- When no source in `sources` was read cleanly, nothing could be compared. The status is `unavailable`, or `not_collected` when every read was `not_collected`, and the exit code is `1`. The output still holds the report and the new history, with the items kept open.
- The status is `empty` only when `complete` is `true` and the report lists nothing. An item that is not checked, resolved or retired keeps it at `ok`.

So a morning on which every reader failed never reads as `ok` or as a clean morning.

### Retiring a source

When the workflow stops reading a source for good, its open items can never be checked again. Without a word, they stay not checked, and no morning is complete again. On the first run without the source, put its name in `retired`. Its open items are listed in `retired`, with a "Retired:" line in the report, and they leave the history. Its resolved items leave too. The source is not expected after that, even though the last run read it. A name in `retired` must not be in `sources`, and no finding can come from it, or the input is refused with `precondition`. A name in `retired` that matches no source of the last run and no item in the history does nothing, and a reason says so, so a misspelt name shows. Take the name out of `retired` after that run. A name left there gives this reason on every later run. The retired items are listed in order by source, then by fingerprint. The cases `test-data/retired-source.json`, `test-data/retired-sources-open-and-resolved.json` and `test-data/retired-only-listed.json` show it.

### Workflows never mix

A history whose `workflow` is not the input's `workflow` is refused with `precondition`. Two workflows that share one history would resolve each other's items.

## Fingerprints

A fingerprint says what the item is and where it is. It never says how much or when. Build it from the source, the kind of finding and the object:

```python
from finding_history import fingerprint
fingerprint("blocking", "blocked_by", "[dbo].[Posts]")   # 'blocking|blocked_by|dbo.posts'
```

The helper ignores case, extra spaces and `[ ]` or `"` quoting, so the same object written two ways gives one key. A reader in another language can build the same key: the three parts in lower case, joined with `|`.

These never belong in a fingerprint:

- Counts, such as the number of blocked sessions or deadlocks.
- Durations, such as the longest wait.
- Times and dates, such as when the event happened.
- Sample values, such as a session ID, a parameter value or a line of query text.

Put them in the finding's other fields, such as `detail`. They pass through to the output.

A number in a fingerprint is a trap. The case `test-data/fingerprint-with-a-number.json` shows it. The key holds the wait time. So the same chain on `dbo.Posts` is new today, and yesterday's key reads as resolved. Every chronic item then looks new each day. The step cannot fix a bad key. It adds a warning to `reasons` when a new key and an earlier key from the same source differ only in their digits. An earlier key is one that was resolved today or is not checked today. Keys from two sources never set off the warning, so `node1/blocking` and `node2/blocking` do not. An object name with digits in it can set off the warning by chance, so treat it as a hint.

## What the step does not catch

- A reader that says `ok` or `empty` and reads the wrong thing. Put a check in front of each reader that proves the reader had data to look at.
- A source that was never read at all, on any run, and is never named in `sources`. List every source that the workflow expects, as `collection-health-gate` does.
- Two different items that share a fingerprint. They count as one.
- Two instances that share one source name. Give each read its own name, as "Building the input" says.

## Use

The engine runs the readers and the checks for each source, then calls this step with their statuses, today's findings and the stored history:

```
python components/finding-history/finding_history.py morning.json
```

On the 13th, a run found blocking on `dbo.Posts` and deadlocks on `dbo.Votes`. On the 14th, the deadlock reader could not reach its source, and the blocking reader found `dbo.Posts` again and `dbo.Comments`. This is `morning.json` for the 14th, with the history that the run of the 13th returned:

```json
{
  "workflow": "morning-check",
  "run_key": "morning-check:2026-01-14",
  "checked_at": "2026-01-14T07:05:00Z",
  "sources": {"blocking": {"status": "ok"}, "deadlocks": {"status": "unavailable"}},
  "findings": [
    {"fingerprint": "blocking|blocked_by|dbo.posts", "source": "blocking", "title": "Sessions blocked on dbo.Posts", "detail": {"blocked_sessions": 6, "longest_wait_seconds": 48}},
    {"fingerprint": "blocking|blocked_by|dbo.comments", "source": "blocking", "title": "Sessions blocked on dbo.Comments", "detail": {"blocked_sessions": 2, "longest_wait_seconds": 12}}
  ],
  "history": {
    "workflow": "morning-check",
    "version": 1,
    "runs": [
      {"run_key": "morning-check:2026-01-13", "checked_at": "2026-01-13T07:05:00Z", "sources": {"blocking": "ok", "deadlocks": "ok"}}
    ],
    "items": {
      "blocking|blocked_by|dbo.posts": {
        "source": "blocking", "title": "Sessions blocked on dbo.Posts", "state": "open",
        "first_seen": "2026-01-13T07:05:00Z", "open_since": "2026-01-13T07:05:00Z", "last_seen": "2026-01-13T07:05:00Z",
        "resolved_at": null, "seen_in": ["morning-check:2026-01-13"]
      },
      "deadlocks|deadlock|dbo.votes": {
        "source": "deadlocks", "title": "Deadlocks on dbo.Votes", "state": "open",
        "first_seen": "2026-01-13T07:05:00Z", "open_since": "2026-01-13T07:05:00Z", "last_seen": "2026-01-13T07:05:00Z",
        "resolved_at": null, "seen_in": ["morning-check:2026-01-13"]
      }
    },
    "before_last_run": null
  }
}
```

The step exits with `0` and returns this, shortened here:

```json
{
  "status": "ok",
  "complete": false,
  "reasons": [
    "deadlocks: today's read was unavailable, so items from it that are missing today stay open as not checked"
  ],
  "report": [
    "New: Sessions blocked on dbo.Comments (blocking).",
    "Not checked: Deadlocks on dbo.Votes (deadlocks). Today's read of deadlocks was unavailable, so it stays open. Last seen 2026-01-13.",
    "Chronic: Sessions blocked on dbo.Posts (blocking). Open 1 day, seen in 2 runs."
  ],
  "new": [{"fingerprint": "blocking|blocked_by|dbo.comments", "runs_seen": 1, "days_open": 0, "...": "..."}],
  "back": [],
  "not_checked": [{"fingerprint": "deadlocks|deadlock|dbo.votes", "source_status": "unavailable", "last_seen": "2026-01-13T07:05:00Z", "...": "..."}],
  "chronic": [{"fingerprint": "blocking|blocked_by|dbo.posts", "first_seen": "2026-01-13T07:05:00Z", "runs_seen": 2, "days_open": 1, "...": "..."}],
  "resolved": [],
  "retired": [],
  "history": {"...": "the new history: store it and pass it in tomorrow"}
}
```

`dbo.Votes` is not resolved, because nobody could look. The engine stores `history` whenever it is not `null`, whatever the exit code, and sends `report` as the morning report. It says "clean" only when `status` is `empty`. When `complete` is false, it says which sources could not be checked, from `reasons`. When `status` is `unavailable` or `not_collected`, it says "could not check" and still sends `report`.
