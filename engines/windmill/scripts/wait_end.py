"""The end of one round of the approval wait (#148, GW16), the "Answer counts or wait_until passed?" step of the loop `wait_loop`.
`answer_body` is the body of the call that ended the wait, `check_resume` the answer of the check step. It gives
resumed, answered, came_in, checked, resume_check, jwt_payload, authorization, requests, resume_url, status, reasons and
deadline_passed. The loop ends when resumed or deadline_passed is true. It decides nothing about the approvals."""
import json
import re
from datetime import datetime, timezone

# Read with fullmatch, not match with a `$`: `$` also matches before a final newline, and a token followed by a newline is no
# token for approval_gate.answer_token (#148 part 9).
TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
# GW28 and GW29 of #243: an answer refused for its size before the check ran is no check, so decide keeps the check before it.
# The 413 of the runner says so with `refused` body_too_large. The refusal of runner_step.py says so with the outcome
# body_too_large of its output. Any other answer with no output, such as a call that the runner did not answer, is a check
# that gave no answer.
TOO_LARGE = "body_too_large"


def check_ran(check):
    output = check.get("output")
    return check.get("refused") != TOO_LARGE and not (isinstance(output, dict) and output.get("outcome") == TOO_LARGE)


def parsed(body):
    if isinstance(body, str):
        try:
            return json.loads(body)
        # JSON nested too deep raises RecursionError, which is not a ValueError: a refused body, not the end of the run.
        except (ValueError, RecursionError):
            return None
    return body


def main(answer_body, check_resume, requests, resume_url, wait_until):
    # Each input comes as one JSON text (workflow_flow.data), so that no collected string is an argument the worker could read as a
    # reference to a variable. answer_body can itself be a text (the body of the call that ended the wait), which stays one.
    answer_body, check_resume, requests, resume_url, wait_until = (
        None if x is None else json.loads(x) for x in (answer_body, check_resume, requests, resume_url, wait_until))
    body = parsed(answer_body)
    check = check_resume if isinstance(check_resume, dict) else {}
    output = check.get("output") if isinstance(check.get("output"), dict) else None
    token = body.get("token") if isinstance(body, dict) else None
    resumed = output is not None and output.get("resume") is True
    try:
        at = datetime.fromisoformat(str(wait_until).replace("Z", "+00:00"))
        passed = datetime.now(timezone.utc) >= at
    except ValueError:
        passed = False
    reasons = output.get("reasons") if output is not None and output.get("reasons") is not None else \
        [check.get("error") or "approval-check-resume gave no answer"]
    came_in = not (isinstance(answer_body, dict) and isinstance(answer_body.get("error"), dict))
    return {"resumed": resumed, "answered": isinstance(token, str) and bool(TOKEN.fullmatch(token)), "came_in": came_in,
            "checked": check_ran(check), "resume_check": output, "jwt_payload": output.get("jwt_payload") if resumed else None,
            "authorization": "Bearer " + str(token) if resumed else None, "requests": requests, "resume_url": resume_url,
            "status": (output or {}).get("status") or check.get("status") or "error", "reasons": reasons,
            "deadline_passed": passed}
