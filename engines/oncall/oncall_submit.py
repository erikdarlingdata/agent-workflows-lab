"""Submits the report of an investigation to Lite. A fixed step, never a call of the agent (#126, part 4, #131).

    python engines/oncall/oncall_submit.py < input.json

Input (JSON object):
    submit  the arguments for submit_investigation_report, as components/investigation-report makes them (`submit` of its
            output). They go to Lite as they are. Lite checks them (verdict, caps, evidence), and this step only needs the
            request_id and the claim_id to name what it sends.

The step asks `tools/list` first, as oncall_claim does: Lite serves submit_investigation_report only when
mcp_allow_investigations is true and mcp_allow_writes is false.

Output: status, lite_status, continue, outcome, request_id, answer, reasons.
    reported          ok, continue true, outcome submitted. The local copy of this claim (oncall_write_report, temporary names)
                      replaces the final files reports/oncall/<request_id>.md and .json, and `promoted` lists their names.
    already_reported  ok, continue true, outcome already_submitted. The request holds a report already (this run's own earlier
                      submit, or another run's), and Lite's own key makes a second submit safe. A final local file that is
                      there stays, because it holds the report that Lite holds, and the temporary file of this claim is
                      removed. A final file that is not there gets the temporary file, so the only local copy is kept, and
                      `promoted` names it.
    Any other answer leaves the local files as they are: the temporary ones stay, and the final ones are not touched.
    any other word of Lite (refused, invalid, lease_lost, not_found, unsupported_format, ...)
                      error, continue false, outcome submit_refused. answer is Lite's answer with the token hidden, so the
                      hints that name the cap or the problem are kept.
    not served        precondition, continue false, outcome submit_not_served. No call was made.
    a failed call, or an answer with no status word   error, continue false, outcome submit_failed. A call that timed out may
                      have reached Lite, so this outcome does not say that the report is not there.
    input that is not valid   precondition, outcome bad_input.
answer is Lite's answer with the token hidden in each string. The step sends nothing but `submit`.
"""
import os
import sys

import oc_common as oc

ANSWERED = {"reported": ("ok", True, "submitted"), "already_reported": ("ok", True, "already_submitted")}


def settle_local_copy(request_id, claim_id, reported, report_dir, reasons):
    """The local copy of the report of this claim (oncall_write_report), once Lite has answered that it holds a report. When
    Lite answered `reported`, the temporary files replace the final ones (an atomic replace, so a final file is never half
    written), because the final files must hold the report that Lite holds. When it answered `already_reported`, another report
    is the one Lite holds, so a final file that is there stays and its temporary file is removed. A final file that is not there
    gets the temporary file by the same replace, because the temporary pair is then the only local copy, and a resent submit
    (the step died after Lite took the report, and an engine ran it again) must not delete it (#193). Returns the final file
    names that were made or replaced. A temporary file that is not there is skipped (the write step did not run for this claim)."""
    promoted = []
    final, temporary = oc.local_paths(request_id, None, report_dir), oc.local_paths(request_id, claim_id, report_dir)
    for kind, path in temporary.items():
        move = reported or not final[kind].exists()
        try:
            if move:
                if path.exists():
                    os.replace(path, final[kind])
                    promoted.append(final[kind].name)
            else:
                path.unlink(missing_ok=True)
        except OSError as e:
            reasons.append(f"the local file {path.name} could not be {'moved' if move else 'removed'}: {e.__class__.__name__}")
    return promoted


def run(doc, config, call=None, list_tools=None, get_token=None, lite_config=None, report_dir=None):
    problem = oc.check_fields(doc, ("submit",))
    if problem:
        return oc.bad_input(problem)
    submit = doc["submit"]
    if not isinstance(submit, dict):
        return oc.bad_input("submit must be the arguments of submit_investigation_report")
    request_id = submit.get("request_id")
    if not isinstance(request_id, str) or not oc.REQUEST_ID.fullmatch(request_id):
        return oc.bad_input("submit.request_id must be the GUID of a request")
    if not isinstance(submit.get("claim_id"), str) or not oc.REQUEST_ID.fullmatch(submit["claim_id"]):
        return oc.bad_input("submit.claim_id must be the GUID of the claim")
    token = ""
    if call is None:
        try:
            call, list_tools, token = oc.client(get_token, lite_config)
        except (RuntimeError, ValueError) as e:
            return oc.result("error", False, "submit_failed", reasons=["Lite could not be reached: " + oc.setup_text(e)],
                             request_id=request_id, answer=None)
    kind, payload = oc.ask(oc.SUBMIT_TOOL, submit, call, list_tools, token)
    if kind == "not_served":
        return oc.result("precondition", False, "submit_not_served", request_id=request_id, answer=None, reasons=[
            "Lite does not serve submit_investigation_report. It is served only when mcp_allow_investigations is true, "
            "mcp_allow_writes is false and a token is set."])
    if kind == "failed":
        return oc.result("error", False, "submit_failed", reasons=[payload], request_id=request_id, answer=None)
    word = oc.lite_word(payload, token)
    if word is None:
        return oc.result("error", False, "submit_failed", reasons=["the answer of submit_investigation_report has no status word"],
                         request_id=request_id, answer=None)
    answer = oc.without_token(payload, token)
    if payload.get("status") in ANSWERED:
        status, cont, outcome = ANSWERED[payload["status"]]
        reasons = [f"Lite answered {word} for request {request_id}"]
        promoted = settle_local_copy(request_id, submit["claim_id"], payload["status"] == "reported", report_dir, reasons)
        return oc.result(status, cont, outcome, word, reasons, request_id=request_id, answer=answer, promoted=promoted)
    return oc.result("error", False, "submit_refused", word, [f"Lite answered {word} to the report of request {request_id}"],
                     request_id=request_id, answer=answer)


if __name__ == "__main__":
    sys.exit(oc.main(run))
