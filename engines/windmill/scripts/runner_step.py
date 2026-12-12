"""One call of a step of the step runner (engines/step-runner), as the n8n HTTP Request steps make it.

It POSTs the body to <runner_url>/steps/<step> with the key header and gives back the runner's answer as it is. A refusal
of the runner (any HTTP status with a JSON object as its body) is an answer, not a failure, like "Never Error" in n8n. A
redirect, a body that cannot be read or is not JSON at any status (200 included), and JSON that is not an object each give
an answer with status error and continue false. The step uses no proxy and follows no redirect, so the key goes to
runner_url only (#485).
A call with no answer (no status line and headers: the connection was refused or dropped, the time ran out first, or the
reply is not HTTP) gives such an answer too, unless raise_when_unreachable is true: then the step fails, so that a Windmill retry can
call it again (only the two report writes use that, as in n8n). Only that case raises, because a retry is safe only when
the request may not have reached the runner. Once the status line and the headers came, the runner got the request and
may have written, so nothing after them raises (field-1's merge reviews of PR 349 and PR 366).
It decides nothing about the morning check.
"""
import http.client
import json
import urllib.error
import urllib.request


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler follows a 302 or a 303 as a GET with the same headers, so it would send the key
    to the new address, which can be another host. With no new request, urllib raises the answer as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def error(text):
    return {"status": "error", "continue": False, "error": text}


def main(step: str, body: str, runner_url: str, runner_key: str, timeout_seconds: int = 60,
         raise_when_unreachable: bool = False, max_body_bytes: int = None):
    # The body comes as one JSON text (workflow_flow.data), so that no collected string is an argument the worker could read as a
    # reference to a variable, such as this step's own runner_key (a value that is not text, such as a dict, is used as it is: the
    # tests call the step so).
    if isinstance(body, str):
        body = json.loads(body)
    # Compact JSON with the characters as they are, in UTF-8: the bytes that n8n posts (JSON.stringify), so the same body is the
    # same size on every engine and max_body_bytes counts the same bytes. A lone surrogate is written as the escape that
    # JSON.stringify writes for it (a plain encode would raise). The text of a number can still differ: the body is the JSON text
    # that the flow's JavaScript wrote, which Python reads and writes again, so a number below 0.0001 (1e-5, 1e-7) has another
    # length than in n8n. That is a few bytes for each such number against max_body_bytes (6,000,000 at most), so it changes the
    # outcome only for a body at the limit, and it is left: writing numbers as JavaScript does would need a float formatter
    # for the sake of a few bytes (L1 of PR 377).
    data =json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")
    # A body over max_body_bytes is not sent, as the runner would refuse it with a 413: the answer is an error whose output
    # names the outcome body_too_large, and the step stops like any other error (#212). A body of exactly max_body_bytes is sent,
    # as the runner refuses only length > max_body_bytes. None checks nothing.
    if max_body_bytes is not None and len(data) > max_body_bytes:
        return {"status": "error", "continue": False, "output": {"outcome": "body_too_large"},
                "error": f"a body of {len(data)} bytes is over max_body_bytes ({max_body_bytes}): not sent"}
    request = urllib.request.Request(
        runner_url.rstrip("/") + "/steps/" + step, data=data, method="POST",
        headers={"Content-Type": "application/json", "X-Step-Runner-Key": runner_key})
    # open returns, or raises an HTTPError, only after it read a status line and the headers.
    try:
        # The empty ProxyHandler keeps the key off any proxy that the environment of the job names (#485).
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)
        answer = opener.open(request, timeout=timeout_seconds)
    except urllib.error.HTTPError as refused:
        answer = refused
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as problem:
        if raise_when_unreachable:
            raise RuntimeError(f"the runner did not answer: {problem.__class__.__name__}") from None
        return error(f"the runner did not answer: {problem.__class__.__name__}")
    with answer:
        if 300 <= answer.code < 400:
            # The new address is not given: it can hold a user and a password.
            return error(f"the runner answered {answer.code}, a redirect, and the step follows no redirect")
        # JSON nested too deep raises RecursionError, which is not a ValueError (field-1's second review of PR 330).
        try:
            doc = json.loads(answer.read().decode("utf-8"))
        except (ValueError, RecursionError, OSError, http.client.HTTPException) as problem:
            return error(f"the runner answered {answer.code} with no JSON: {problem.__class__.__name__}")
    # The next step reads continue of the answer, so an answer that is not an object is an error, as in lite_call.
    return doc if isinstance(doc, dict) else error("the runner's answer is JSON but not an object")
