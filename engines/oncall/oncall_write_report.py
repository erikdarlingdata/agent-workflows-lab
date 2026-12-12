"""Writes the local copy of an on-call report: reports/oncall/<request_id>.md and .json (#126, part 4, R5, R10, #131).

    python engines/oncall/oncall_write_report.py < input.json

The flow writes this copy first, then submits, then finishes the run (R5), so a crash after the submit still leaves the file.

Input (JSON object):
    request_id    the id of the request, a GUID. It is part of the file name, so nothing else is read.
    report        the arguments for submit_investigation_report (`submit` of components/investigation-report). Its request_id
                  must be this request_id.
    request       optional: brief.request of the claim. Only server, family and first_metric are read, as text.
    proposed_fix  optional: the proposed_fix of the investigation, {what, why, how_to_test}. It goes in the local files only,
                  marked "for a person, not sent". The submit never carries it.

Never touches the final files. It writes this run's report under temporary names next to them, reports/oncall/<request_id>.<claim_id>.md.tmp
and .json.tmp (the claim_id is the one of the report), and replaces those when the same claim writes again. oncall_submit
moves them to <request_id>.md and .json only when Lite answers `reported`. When Lite answers `already_reported` it makes no final file,
and removes a temporary file only when its final file is there (the others stay, with a reason line).
So when a run ends, the final files hold the report that Lite holds for the request, never one that Lite did not get: a run that
takes over from another one writes a different report, and keeping the first run's files would show a person a report that
Lite never had (#131).

Output: status, lite_status, continue, outcome, request_id, written, reasons.
    ok            written lists the two temporary file names (md, then json). continue is true.
    precondition  the input is not valid. Outcome bad_input, continue false.
    error         a file could not be written. Outcome write_failed, continue false.
The folder is reports/oncall under the root of the repository, and .gitignore lists it (R10).
"""
import json
import re
import sys

import oc_common as oc
import mc_common as mc

FIX_NOTE = "for a person, not sent"
REQUEST_FIELDS = ("server", "family", "first_metric")


def read_request(request):
    """The text fields of brief.request that the file shows, or raises ValueError."""
    if request is None:
        return {}
    if not isinstance(request, dict):
        raise ValueError("request must be an object or null")
    out = {}
    for name in REQUEST_FIELDS:
        value = request.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"request.{name} must be text")
        if value is not None:
            out[name] = value
    return out


def read_fix(fix):
    if fix is None:
        return None
    if not isinstance(fix, dict) or not all(isinstance(fix.get(k), str) and fix[k] for k in ("what", "why", "how_to_test")):
        raise ValueError("proposed_fix must be an object with what, why and how_to_test as text")
    return {"what": fix["what"], "why": fix["why"], "how_to_test": fix["how_to_test"], "note": FIX_NOTE}


def fenced(text):
    """The text as a fenced block, each line with its hidden characters written as escapes. The fence is longer than any run of
    backticks in the text, so the text of the agent (a summary can hold a link, an image or a heading) is shown as text and never
    rendered, and a control character never reaches the file."""
    lines = [mc.shown(line) for line in str(text).replace("\r\n", "\n").split("\n")]
    fence = "`" * max(3, max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0) + 1)
    return "\n".join([fence, *lines, fence])


def code(text):
    """The text on one line in a code span, its hidden characters written as escapes. The fence of the span is longer than any run
    of backticks inside it, so a name with Markdown or HTML in it shows as text."""
    shown = mc.shown(text) or "(empty)"
    fence = "`" * (max((len(run) for run in re.findall(r"`+", shown)), default=0) + 1)
    pad = " " if shown.startswith("`") or shown.endswith("`") else ""
    return f"{fence}{pad}{shown}{pad}{fence}"


def evidence_lines(evidence):
    """The evidence of the report (a JSON text, as Lite takes it) as list lines. Text that is not a list of entries is shown as it is."""
    try:
        entries = json.loads(evidence) if isinstance(evidence, str) else evidence
    except ValueError:
        entries = None
    if not isinstance(entries, list):
        return [fenced(evidence)]
    lines = []
    for e in entries:
        if isinstance(e, dict):
            lines.append(f"- {code(e.get('tool'))}: {code(e.get('key_numbers'))} ({code(e.get('basis'))})")
        else:
            lines.append("- " + code(str(e)))
    return lines


def markdown(request_id, report, request, fix):
    lines = [f"# On-call report {request_id}", "", f"- Verdict: {code(report.get('verdict'))}"]
    for name in REQUEST_FIELDS:
        if name in request:
            lines.append(f"- {name.replace('_', ' ').capitalize()}: {code(request[name])}")
    lines += ["", "## Root cause", "", fenced(report.get("root_cause")), "", "## Summary", "", fenced(report.get("summary")),
              "", "## Evidence", ""] + evidence_lines(report.get("evidence"))
    if fix:
        lines += ["", f"## Proposed fix ({FIX_NOTE})", "", "What:", "", fenced(fix["what"]), "", "Why:", "", fenced(fix["why"]), "",
                  "How to test:", "", fenced(fix["how_to_test"])]
    return "\n".join(lines) + "\n"


def run(doc, config, report_dir=None):
    problem = oc.check_fields(doc, ("request_id", "report"), ("request", "proposed_fix"))
    if problem:
        return oc.bad_input(problem)
    request_id, report = doc["request_id"], doc["report"]
    if not isinstance(request_id, str) or not oc.REQUEST_ID.fullmatch(request_id):
        return oc.bad_input("request_id must be the GUID of a request")
    if not isinstance(report, dict) or report.get("request_id") != request_id:
        return oc.bad_input("report must be the arguments of submit_investigation_report for this request_id")
    if not isinstance(report.get("claim_id"), str) or not oc.REQUEST_ID.fullmatch(report["claim_id"]):
        return oc.bad_input("report.claim_id must be the GUID of the claim")
    try:
        request, fix = read_request(doc.get("request")), read_fix(doc.get("proposed_fix"))
    except ValueError as e:
        return oc.bad_input(str(e))
    paths = oc.local_paths(request_id, report["claim_id"], report_dir)
    texts = {"md": markdown(request_id, report, request, fix),
             "json": json.dumps({"request_id": request_id, "request": request, "report": report, "proposed_fix": fix},
                                indent=2, ensure_ascii=True) + "\n"}
    written = []
    try:
        paths["md"].parent.mkdir(parents=True, exist_ok=True)
        for kind, path in paths.items():
            with open(path, "w", encoding="utf-8", newline="\n") as f:  # a temporary name of this claim: a second write replaces it
                f.write(texts[kind])
            written.append(path.name)
    except OSError as e:
        return oc.result("error", False, "write_failed", request_id=request_id, written=written,
                         reasons=[f"a report file could not be written: {e.__class__.__name__}: {mc.shown(e, 200)}"])
    return oc.result("ok", True, request_id=request_id, written=written, reasons=[f"wrote {', '.join(written)}"])


if __name__ == "__main__":
    sys.exit(oc.main(run))
