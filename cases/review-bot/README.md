# Review bot cases

This folder holds an eval case set for an agent that reviews pull requests. It also holds the grader and the pass bar.

## What the case set is

The set has 24 cases. Each case is a real, public pull request of `erikdarlingdata/PerformanceMonitor`.

Each case lists the findings that a check against the code verified. A case with no findings is a clean pull request. A good reviewer reports nothing serious on it.

The cases fall into three groups:

- `should-fix`: 16 cases. Each has at least one verified blocker or should-fix finding.
- `nits-only`: 4 cases. Each has only verified nits.
- `clean`: 4 cases. Each has no verified findings.

## Files

- `cases/*.json`: one file for each case.
- `ACCEPTANCE.md`: the pass bar.
- `review-prompt.md`: the task text that the reviewer gets. `<tree>`, `<diff>` and `<commits>` stand for the three paths that the reviewer may read.
- `grade.py`: builds the grading prompt and adds up the grades. It needs Python 3 and nothing else.

## Case file fields

- `id`: the case id, for example `pm-10639`.
- `repo`, `pr`: the repository and the pull request number.
- `event`: the event that started the review.
- `head_sha`, `base_sha`: the head of the pull request at the event, and its base commit. Later commits of the pull request are not in the case.
- `diff_files`, `diff_lines`: the size of the diff.
- `group`: `should-fix`, `nits-only` or `clean`.
- `reach`: what the reviewer could reach. All cases here are `github-only`.
- `known_findings`: the verified findings. Each has an `id`, a `severity` (`blocker`, `should-fix` or `nit`), a `summary`, a `where`, `found_by` (which earlier reviewers found it), `verified` and, on one finding, `needs_run`.
- `needs_run`: `true` marks a finding that a reviewer cannot reach under `review-prompt.md`, which allows no builds and no tests (it takes a run, for example to measure a size). `grade.py score` leaves it out of the must-find count and out of the missed blockers, and prints it on its own line.
- `unverified_findings`: items that an earlier review raised and that nobody verified. The grader never sees them.
- `source`: a line of the owner's notes file, `catches.md line <n>`. That file is not in this repository.

## How a run works

1. Clone `erikdarlingdata/PerformanceMonitor`.
2. For each case, export the head as a plain tree: `git archive <head_sha>`, unpacked into an empty folder. The tree has no `.git`, so the reviewer cannot read history.
3. Write `git diff <base_sha> <head_sha>` to a file. Write `git log --format='%h %s' <base_sha>..<head_sha>` to a second file.
4. Give the reviewer `review-prompt.md` with the three paths filled in. The reviewer may read only those paths. Give it no network. Run one fresh review for each case. Save each review as `<id>.review.md`.
5. Grade each review with a second model. Run `python3 grade.py prompt cases/<id>.json <id>.review.md`. Give the output to the grader. Save its JSON answer as `<id>.grade.json`.
6. Run `python3 grade.py score cases <grades dir>`. It prints these totals:
   - must-find findings found, out of all blocker and should-fix findings (a `needs_run` finding is not counted)
   - verified nits found, out of all verified nits
   - missed blockers
   - findings that need a run, on their own line
   - extra findings, by severity

   A case with no grade file is named, its findings count as missed, and `score` exits 2.

An extra finding is not a false alarm until someone checks it against the code.

## Held-out set

A second set of cases exists. It is kept off this repository until the shadow run ends. Nobody tunes the agent against it.

## Round 1 (2026-12-10)

- 24 cases. 25 verified blocker and should-fix findings, of which 24 count: one blocker (pm-10818 F1) is marked `needs_run`, because a reviewer had to run the code to measure a size and `review-prompt.md` allows no run.
- One fresh review for each case.
- Opus found 11 of 24 (46%). Sol found 16 of 24 (67%). Together they found 19 of 24 (79%). These are the same finds as before, out of 24 instead of 25.
- Both missed the needs-run blocker. It is not a missed blocker of this count.
- Extra serious findings, checked against the code:
  - Opus reported 23: 8 real, 11 real but minor, 3 wrong, 1 unsure.
  - Sol reported 42: 12 real, 24 real but minor, 6 wrong.
- Cost for each case: $0.50 for Opus, $0.26 for Sol. This is the measured cost of round 1. The $1.10 to $1.30 in `ACCEPTANCE.md` is the cost of the live review agent's full Opus review per pull request, which sized the $40 cap (with a few cents per case for grading). The eval reviewer measured $0.50 per case on Opus.

Caveat: 20 of the 24 counted findings came from earlier Sol reviews, so the set favours Sol. On the other 4, both found 2.
