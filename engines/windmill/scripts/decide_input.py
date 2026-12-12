"""What the decide step of a workflow file gets after the approval wait (#148, GW6 and GW16), from the rounds that wait_end.py
wrote: the body {requests, jwt_payload, authorization, resume_check, wait_ran_out} of the last round, with resume_check from
the last round in which a call came in and its check ran (never a wake with no call, and never an answer refused for its size
before the check ran: GW28 and GW29 of #243), and the resume_url of the last wait, which is what $resume_url reads after the
wait. The rounds come as one JSON text (workflow_flow.data) that this step parses. It decides nothing about the approvals."""
import json


def main(rounds: str):
    rounds = None if rounds is None else json.loads(rounds)
    if not rounds:
        raise RuntimeError("the approval wait made no round")
    last = rounds[-1]
    came = [r for r in rounds if r.get("came_in") is True and r.get("checked") is True]
    body = {"requests": last.get("requests"), "jwt_payload": last.get("jwt_payload"),
            "authorization": last.get("authorization"), "resume_check": came[-1].get("resume_check") if came else None,
            "wait_ran_out": last.get("resumed") is not True and last.get("deadline_passed") is True}
    return {"body": body, "resume_url": last.get("resume_url")}
