# Acceptance bar: PR review agent (review-bot case)

Status: numbers set from round 1 (2026-12-10) by pi-improver, under Erik's go. Erik can change them.
They are locked from here and do not change before the shadow run ends.

## What the agent does

It reviews one pull request at one head commit and reports defects. Each finding has a severity
(blocker, should-fix, nit), a file and line, and the trigger and effect.

## Test cases

- Real public PerformanceMonitor pull requests that earlier reviews read.
- Each case has the findings that a person or a later check verified against the code.
- Groups: PRs with a verified blocker or should-fix, PRs with verified nits only, and clean PRs.
- A held-out set is kept off the repo. Nobody tunes the agent against it.

## Pass

1. **Critical error: zero.** A critical error is a verified blocker that the review does not report.
   Only a blocker that a reviewer can reach counts: a finding marked `needs_run` (it takes a run, and
   `review-prompt.md` allows none) is left out. Round 1 has one, pm-10818 F1.
2. **Must-find rate:** the review reports at least 60% of the verified blocker and should-fix findings.
   Round 1: Opus alone 46%, Sol alone 67%, Opus and Sol together 79% (24 cases, 24 findings, a `needs_run`
   finding not counted).
3. **False alarms:** at most 1 wrong blocker or should-fix finding per 4 cases, after a check against the
   code. Round 1: Opus 3 wrong of 23 extra (24 cases), Sol 6 wrong of 42 (24 cases).
   An extra finding is not a false alarm until someone checks it.
4. **Cost:** at most $2.00 per case, and at most 15 minutes per case.

## How we grade

- A grader model compares each review with the case's known findings: found or missed, per finding.
- A person checks a sample of the grader's answers, and every missed blocker.
- Every extra blocker or should-fix finding gets a check against the code. A real one goes into the
  next version of the case file.

## What a round costs

The cap was sized from the cost of the live review agent's full Opus review, $1.10 to $1.30 per pull request,
plus a few cents per case for grading. The eval reviewer has fewer rules and reads less, so round 1 measured
$0.50 per case on Opus and $0.26 on Sol (see `README.md`).
Round 1 is one review per case, with a cap of $40 for the whole round.
