"""Decides whether the run goes on after the investigation. A fixed step, never a call of the agent (#126 R5, GW33 point 4 on #148).

    python engines/oncall/oncall_investigation_check.py < input.json

Input (JSON object):
    investigation  the output of investigation-step (the path `investigation.output` of a file), or null when that step gave no
                   output. A file's path gives null for the runner's answer with no output, and leaves the key out when the path
                   gives nothing (the step was skipped, or its answer is not there), so a missing key and null are read alike: the
                   investigation gave no output. An output that is not an object is no output either.

The rule is the one the flow driver had in its own code before this step, moved here because a file's `on_false` is one word for an
entry and cannot say it: the run stops with no report when the investigation's `continue` is not true and its status is `error` or
`precondition`, or it gave no output. `unavailable` and `not_collected` go on to a report (a report is written from what is known),
and so does any answer with `continue` true.

Output: status, lite_status, continue, outcome, reasons.
    stop     the investigation's status (error or precondition), or error when it gave no output or no status word. continue
             false, outcome investigation_failed.
    go on    ok, continue true, outcome null.
    input that is not valid   precondition, outcome bad_input (an unknown field).
"""
import sys

import oc_common as oc

STOPS_ON = ("error", "precondition")


def run(doc, config):
    problem = oc.check_fields(doc, (), ("investigation",))
    if problem:
        return oc.bad_input(problem)
    investigation = doc.get("investigation")
    if not isinstance(investigation, dict):
        return oc.result("error", False, "investigation_failed", reasons=["the investigation gave no output"])
    status = investigation.get("status")
    if investigation.get("continue") is not True and (status in STOPS_ON or status is None):
        return oc.result(status or "error", False, "investigation_failed",
                         reasons=[f"the investigation stopped with status {status or 'none'} and did not go on"])
    return oc.result("ok", True)


if __name__ == "__main__":
    sys.exit(oc.main(run))
