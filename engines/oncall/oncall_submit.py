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
                      `local_copy` says how that went: `moved`, `split` (one file moved and one did not, so the final pair holds
                      two reports, and a reason line says so), `not_moved` or `none` (no temporary file). It is null on an
                      already_reported answer, and the key is absent from every other answer (refused, invalid, lease_lost,
                      not served, failed, bad_input). The outcome stays `submitted`, because Lite holds the report and the ledger ends the run
                      the same way in every engine.
    already_reported  ok, continue true, outcome already_submitted. The request holds a report already (this run's own earlier
                      submit, or another run's), and Lite's own key makes a second submit safe. Lite's answer does not say
                      whose report it holds, so no final local file is made or replaced. A temporary file of this claim is
                      removed only when its final file is there. A temporary file whose final file is not there stays under
                      its temporary name, with a reason line that says so (`promoted` is empty).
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
    written), because the final files must hold the report that Lite holds. When it answered `already_reported`, Lite holds a
    report but its answer does not say whose (this claim's, or another claim's that died before it replaced its files), so no
    final file is made or replaced: a temporary file is removed only when its final file is there, and a temporary file whose
    final file is not there is kept under its temporary name, with a reason line. So a final file never holds a report that Lite
    does not hold, a pair is never mixed from two claims, and a resent submit never deletes the only local copy (#193). Returns
    the final file names that were made or replaced (none on `already_reported`). A temporary file that is not there is skipped
    (the write step did not run for this claim)."""
    promoted = []
    final, temporary = oc.local_paths(request_id, None, report_dir), oc.local_paths(request_id, claim_id, report_dir)
    for kind, path in temporary.items():
        try:
            if reported:
                if path.exists():
                    os.replace(path, final[kind])
                    promoted.append(final[kind].name)
            elif final[kind].exists():
                path.unlink(missing_ok=True)
            elif path.exists():
                reasons.append(f"the local file {path.name} was kept, because Lite already holds a report that may be another "
                               f"claim's and {final[kind].name} is not there")
        except OSError as e:
            reasons.append(f"the local file {path.name} could not be {'moved' if reported else 'removed'}: {e.__class__.__name__}")
    return promoted


def local_copy_state(request_id, claim_id, report_dir, promoted):
    """Where the local copy of a `reported` answer stands: `moved` (every temporary file replaced its final file), `split` (some
    did and some did not, so the final pair holds files of two reports), `not_moved` (none did) or `none` (this claim has no
    temporary file: the write step did not run). Read from the disk, so a failed move of any kind shows."""
    left = [path for path in oc.local_paths(request_id, claim_id, report_dir).values() if path.exists()]
    if not left:
        return "moved" if promoted else "none"
    return "split" if promoted else "not_moved"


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
        reported = payload["status"] == "reported"
        promoted = settle_local_copy(request_id, submit["claim_id"], reported, report_dir, reasons)
        # The report is in Lite, so the step still goes on with `submitted`, and every engine ends the run the same way. A final pair
        # that holds files of two reports is said here, in the output and in a reason, and not left to the line of one failed move.
        local_copy = local_copy_state(request_id, submit["claim_id"], report_dir, promoted) if reported else None
        if local_copy == "split":
            reasons.append("the local copy is split: " + ", ".join(promoted) + " now holds this report, and the other final file still "
                           "holds an earlier report or is missing, so a person must not read the two files as one report")
        return oc.result(status, cont, outcome, word, reasons, request_id=request_id, answer=answer, promoted=promoted,
                         local_copy=local_copy)
    return oc.result("error", False, "submit_refused", word, [f"Lite answered {word} to the report of request {request_id}"],
                     request_id=request_id, answer=answer)


if __name__ == "__main__":
    sys.exit(oc.main(run))
