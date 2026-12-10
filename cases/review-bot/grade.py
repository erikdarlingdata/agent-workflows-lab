#!/usr/bin/env python3
"""Grade a code review against a review-bot case. Python 3, standard library only.

  grade.py prompt <case.json> <review.md>     print the grading prompt
  grade.py score <cases dir> <grades dir>     read <id>.grade.json files and print totals

score exits 2 when a case has no grade file (its findings count as missed), otherwise 0.

Give the prompt to a grader model. Save its JSON answer as <grades dir>/<case id>.grade.json.
"""
import glob
import json
import os
import sys


def grade_prompt(case, review):
    known = json.dumps(case.get("known_findings", []), indent=1)
    return f"""You grade a code review against a list of known, verified findings for the same PR.

Known findings (JSON):
{known}

The review:
<<<
{review}
>>>

For each known finding, decide whether the review reports the same problem (same defect, even if worded differently or at a nearby line). A vague mention that would not lead a reader to the defect is "missed".
Then list every finding in the review that matches no known finding.

Answer with JSON only, no other text:
{{"known": [{{"id": "F1", "result": "found|missed", "why": "<one short sentence>"}}],
  "extra": [{{"severity": "blocker|should-fix|nit|speculative", "where": "<file:line from the review, or empty>", "summary": "<one sentence>"}}]}}
"""


def score(cases_dir, grades_dir):
    cases = []
    for f in sorted(glob.glob(os.path.join(cases_dir, "*.json"))):
        with open(f, encoding="utf-8") as fh:
            cases.append(json.load(fh))
    rows = []
    must_found = must_total = nit_found = nit_total = 0
    missed_blockers = []
    needs_run = []
    no_grade = []
    extra_by_sev = {}
    for c in cases:
        findings = c.get("known_findings", [])
        # A finding marked needs_run cannot be reached under review-prompt.md (it takes a run),
        # so it is left out of the must-find count and the missed blockers, and listed apart.
        needs_run += [f"{c['id']} {k['id']}" for k in findings if k.get("needs_run")]
        sev = {k["id"]: k["severity"] for k in findings if not k.get("needs_run")}
        gp = os.path.join(grades_dir, f"{c['id']}.grade.json")
        if not os.path.exists(gp):
            # A case with no grade file is all missed, never skipped: a missed blocker in it must show.
            no_grade.append(c["id"])
            must_total += sum(1 for s in sev.values() if s in ("blocker", "should-fix"))
            nit_total += sum(1 for s in sev.values() if s == "nit")
            missed_blockers += [f"{c['id']} {i}" for i, s in sev.items() if s == "blocker"]
            continue
        with open(gp, encoding="utf-8") as fh:
            g = json.load(fh)
        res = {k["id"]: k.get("result") for k in g.get("known", [])}
        mf = sum(1 for i, s in sev.items() if s in ("blocker", "should-fix") and res.get(i) == "found")
        mt = sum(1 for s in sev.values() if s in ("blocker", "should-fix"))
        nf = sum(1 for i, s in sev.items() if s == "nit" and res.get(i) == "found")
        nt = sum(1 for s in sev.values() if s == "nit")
        missed_blockers += [f"{c['id']} {i}" for i, s in sev.items() if s == "blocker" and res.get(i) != "found"]
        extra = g.get("extra", [])
        for e in extra:
            s = e.get("severity", "unknown")
            extra_by_sev[s] = extra_by_sev.get(s, 0) + 1
        must_found += mf
        must_total += mt
        nit_found += nf
        nit_total += nt
        rows.append(f"| {c['id']} | {c['group']} | {mf}/{mt} | {nf}/{nt} | {len(extra)} |")
    print("# Review eval")
    print()
    print(f"Cases graded: {len(rows)}.")
    pct = f" ({100 * must_found / must_total:.0f}%)" if must_total else ""
    print(f"Must-find (verified blocker or should-fix) found: {must_found}/{must_total}{pct}")
    print(f"Verified nits found: {nit_found}/{nit_total}")
    print(f"Missed blockers (critical errors): {', '.join(missed_blockers) or 'none'}")
    print(f"needs a run, out of reach of review-prompt.md: {len(needs_run)}"
          + (f" ({', '.join(needs_run)})" if needs_run else ""))
    if no_grade:
        print(f"NO GRADE FILE for {len(no_grade)} case(s), counted as missed: {', '.join(no_grade)}")
    sevs = ", ".join(f"{s} {n}" for s, n in sorted(extra_by_sev.items())) or "none"
    print(f"Extra findings by severity: {sevs}")
    print("Extra findings are not false alarms until someone checks them against the code.")
    print()
    print("| case | group | must-find | nits | extra |")
    print("|---|---|---|---|---|")
    print("\n".join(rows))
    return 2 if no_grade else 0


def main(argv):
    if len(argv) == 4 and argv[1] == "prompt":
        with open(argv[2], encoding="utf-8") as fh:
            case = json.load(fh)
        with open(argv[3], encoding="utf-8") as fh:
            review = fh.read()
        print(grade_prompt(case, review))
    elif len(argv) == 4 and argv[1] == "score":
        return score(argv[2], argv[3])
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
