"""Claims one investigation request in Lite. A fixed step, never a call of the agent (#126, part 4, #131).

    python engines/oncall/oncall_claim.py < input.json

Input (JSON object):
    request_id  the id of the request that `pick` chose, a GUID as Lite writes it

The agent_id is `agent_id` of config.json. Lite takes the claim as the lock: only one claim of a request succeeds, so two
polls at the same moment cannot both work it.

The step asks `tools/list` first. Lite serves claim_investigation_request only when mcp_allow_investigations is true and
mcp_allow_writes is false, and answers a tool it does not serve as unknown, which reads like a typo. So a list without the
tool is `precondition`, outcome `claim_not_served`, and the reason says to turn writes off.

Output: status, lite_status, continue, outcome, request_id, claim, reasons.
    status        one of the runner's six words. The word that Lite answered is lite_status.
    claimed       ok, continue true. claim is Lite's answer (claim_id, lease_until, the brief), which components/
                  investigation-request `to-finding` and oncall_window read.
    already_claimed or any other word of Lite that is not claimed (not_open, not_found, invalid, ...)
                  empty, continue false, outcome claim_refused: a clean stop. claim is {status, message} of Lite's answer
                  only, with the token hidden.
    not served    precondition, continue false, outcome claim_not_served. No call was made.
    a failed call, an answer with no status word, or a claimed answer that does not name this request and a claim_id
                  error, continue false, outcome claim_failed.
    input that is not valid, or an agent_id that Lite would refuse  precondition, outcome bad_input.
The token of Lite is hidden in every text of Lite that the step writes.
"""
import sys

import oc_common as oc
import mc_common as mc


NOT_SERVED = ("Lite does not serve claim_investigation_request. It is served only when mcp_allow_investigations is true, "
              "mcp_allow_writes is false and a token is set, so turn writes off in settings.json, restart Lite and poll again.")


def claim_arguments(request_id, config):
    agent = config.get("agent_id")
    if not isinstance(agent, str) or not oc.AGENT_ID.fullmatch(agent):
        return None, "agent_id of config.json must be 1 to 64 letters, digits and . _ : -"
    return {"request_id": request_id, "agent_id": agent}, None


def refusal(answer, word, token):
    """The claim of a refused answer: Lite's word and message only, never the rest of the answer."""
    return {"status": word, "message": mc.shown(mc.message_text(answer), 200, token)}


def run(doc, config, call=None, list_tools=None, get_token=None, lite_config=None):
    problem = oc.check_fields(doc, ("request_id",))
    if problem:
        return oc.bad_input(problem)
    request_id = doc["request_id"]
    if not isinstance(request_id, str) or not oc.REQUEST_ID.fullmatch(request_id):
        return oc.bad_input("request_id must be the GUID of a request")
    arguments, problem = claim_arguments(request_id, config)
    if problem:
        return oc.bad_input(problem)
    token = ""
    if call is None:
        try:
            call, list_tools, token = oc.client(get_token, lite_config)
        except (RuntimeError, ValueError) as e:
            return oc.result("error", False, "claim_failed", reasons=["Lite could not be reached: " + oc.setup_text(e)],
                             request_id=request_id, claim=None)
    kind, payload = oc.ask(oc.CLAIM_TOOL, arguments, call, list_tools, token)
    if kind == "not_served":
        return oc.result("precondition", False, "claim_not_served", reasons=[NOT_SERVED], request_id=request_id, claim=None)
    if kind == "failed":
        return oc.result("error", False, "claim_failed", reasons=[payload], request_id=request_id, claim=None)
    word = oc.lite_word(payload, token)
    if word is None:
        return oc.result("error", False, "claim_failed", reasons=["the answer of claim_investigation_request has no status word"],
                         request_id=request_id, claim=None)
    if payload.get("status") != "claimed":
        return oc.result("empty", False, "claim_refused", word,
                         [f"Lite answered {word} to the claim of the request, so no run works it"],
                         request_id=request_id, claim=refusal(payload, word, token))
    claim_id = payload.get("claim_id")
    # The claim_id is part of a file name in oncall_write_report and a field of the report, which refuses anything but a GUID one
    # step later: it is checked here, where the claim is taken.
    if payload.get("request_id") != request_id or not isinstance(claim_id, str) or not oc.REQUEST_ID.fullmatch(claim_id):
        return oc.result("error", False, "claim_failed", word,
                         ["Lite answered claimed, but the answer does not name this request and a claim_id that is a GUID"],
                         request_id=request_id, claim=None)
    return oc.result("ok", True, None, word, [f"claimed request {request_id} as {arguments['agent_id']}"],
                     request_id=request_id, claim=oc.without_token(payload, token))


if __name__ == "__main__":
    sys.exit(oc.main(run))
