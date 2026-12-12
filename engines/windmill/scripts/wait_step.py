"""One wait for the approver's answer (#285). The flow suspends after this step, and the signed resume link of the wait is
the link of this step's own job. Windmill CE makes that link only when the step runs, and a new one each time it runs,
because the link holds the id of the job. So each wait, before the flow suspends:

1. gets the signed resume link and cancel link of its own job (resume_urls, with the job's own token);
2. has the runner step morning-check-build-approvals make the requests of the night again for that link, with the `now`
   of the first build. The request IDs and wait_until stay the same, and the approval file names the link of this wait.
   So the approver signs for this wait, and approval-check-resume refuses a token for an earlier wait (its `aud`);
3. starts a job at wait_until that calls the cancel link of this wait. CE takes no expression for the timeout of a wait,
   so this job ends the wait at wait_until. The fixed timeout of the flow is only the longest that one wait can last.
   When wait_until is less than DEADLINE_LEAD_SECONDS away, the job starts that many seconds from now.

It gives back the link, the requests of this wait and wait_until. It judges no answer: approval-check-resume does. It fails
the run when Windmill gives no link of this job, or when the requests made again are not the requests of the first build
at the link of this wait, so that no answer is ever checked against the requests of another wait. The requests made again
must have the request IDs and wait_until of the first build, and each one must be the first build's request of the same ID,
compared by ID and not by place in the list, in every field but two: request.resume_url, which must be the link of this
wait, and reused, which is true on every rebuild and which no later step reads.
It calls Windmill and the runner with no proxy, and it follows no redirect, so the job's token and the key go to their own
addresses only. A redirect fails the run with its code and no part of its new address.
A rebuild with no answer (no status line and headers came: the runner may not have got the request) fails the step with
RunnerDidNotAnswer. The retry of this step in the built flow takes only that error, by its name (retry_if), and runs the step
again as a new job, so the new try gets a new link and makes the requests again for it (#495). The step raises that error
only while a retry starts DEADLINE_LEAD_SECONDS or more before wait_until (retry_left), so a retry moves no end of the
wait. A refusal, an answer that is not JSON and every other failure raise RuntimeError, and they fail the run at once.
Standard library only.
"""
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# The job that ends the wait at wait_until. It calls the cancel link of one wait. When that wait has ended already,
# Windmill refuses the call and nothing changes.
DEADLINE = (
    "import urllib.error, urllib.request\n"
    "def main(cancel_url: str):\n"
    "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "    call = urllib.request.Request(cancel_url, data=b'{}', method='POST', headers={'Content-Type': 'application/json'})\n"
    "    try:\n"
    "        with opener.open(call, timeout=60) as answer:\n"
    "            return {'status': answer.status}\n"
    "    except urllib.error.HTTPError as refused:\n"
    "        return {'status': refused.code}\n"
)


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler follows a 302 or a 303 as a GET with the same headers, so it would send the
    key or the job's token to the new address, which can be another host (#484). With no new request, urllib raises the
    answer as an HTTPError. Windmill puts each script of the flow inline in its own step, so this step cannot import the
    handler of runner_step.py, and this is a copy of it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Windmill and the runner are each called at their own address, never through a proxy and never at the address of a
# redirect, so the job's token and the key go to that address only (#484, #485).
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)
# A job set for a time that has passed may cancel the wait before the flow suspends, so it starts about this far ahead.
DEADLINE_LEAD_SECONDS = 5
# The retry of this step in the built flow starts a new try this many seconds after a try that failed (its constant seconds).
RETRY_SECONDS = 2
# The two fields of a request made again that may differ from the first build's request of the same ID:
# - request.resume_url, the link that the rebuild was made for. It is checked on its own to be the link of this wait.
# - reused, false in the first build and true in every rebuild, because the first build stored the requests of the night
#   and the rebuild takes each of them again. No later step reads it.
# Every other field, finding_id, shows and each field of request, must be the first build's.
FREE_FIELDS = ("reused",)
FREE_REQUEST_FIELDS = ("resume_url",)
# A field that one of the two requests has and the other has not.
MISSING = object()


class RunnerDidNotAnswer(RuntimeError):
    """The runner gave the rebuild no status line and headers, and a retry still has time before wait_until. Windmill gives
    the flow the name of the class of the error, and the retry_if of this step in the built flow retries only this name."""


def retry_left(wait_until):
    """Whether a retry of this step, RETRY_SECONDS from now, starts DEADLINE_LEAD_SECONDS or more before wait_until. Then the
    try of the retry starts its deadline job at wait_until, as a try in time does. A wait_until that cannot be read gives
    False."""
    try:
        end = datetime.strptime(wait_until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) + timedelta(seconds=RETRY_SECONDS + DEADLINE_LEAD_SECONDS) <= end


def windmill(method, path, body=None):
    base = os.environ["WM_BASE_URL"].rstrip("/")
    call = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode("utf-8"), method=method,
                                  headers={"Authorization": "Bearer " + os.environ["WM_TOKEN"], "Content-Type": "application/json"})
    try:
        with DIRECT.open(call, timeout=60) as answer:
            return answer.read().decode("utf-8")
    except urllib.error.HTTPError as refused:
        refused.close()
        name = path.split('?')[0].split('/')[4]
        if 300 <= refused.code < 400:
            # The new address is not given: it can hold a user and a password.
            raise RuntimeError(f"Windmill answered {refused.code}, a redirect, to {method} {name}, and the step follows no "
                               "redirect") from None
        raise RuntimeError(f"Windmill answered {refused.code} to {method} {name}") from None
    except (urllib.error.URLError, OSError) as problem:
        raise RuntimeError(f"Windmill did not answer: {problem.__class__.__name__}") from None


def build_again(runner_url, runner_key, body, timeout_seconds, wait_until, max_body_bytes=None):
    """The output of morning-check-build-approvals, as runner_step.py calls it, but through DIRECT and so with no proxy. Any
    answer that is not one is an error, and so is a redirect. A call with no answer raises RunnerDidNotAnswer while
    retry_left(wait_until) is true, and RuntimeError after that. A body over max_body_bytes is not sent (#212, as runner_step.py):
    RuntimeError, which the wait does not retry."""
    # The bytes that runner_step.py posts and n8n posts (compact JSON, the characters as they are): see runner_step.py.
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")
    if max_body_bytes is not None and len(data) > max_body_bytes:
        raise RuntimeError(f"body_too_large: a body of {len(data)} bytes is over max_body_bytes ({max_body_bytes}): not sent")
    call = urllib.request.Request(
        runner_url.rstrip("/") + "/steps/morning-check-build-approvals", data=data, method="POST",
        headers={"Content-Type": "application/json", "X-Step-Runner-Key": runner_key})
    # open returns, or raises an HTTPError, only after it read a status line and the headers. Only a failure before that is
    # a call with no answer, after which the runner may not have got the request. Once they came, the runner got it.
    try:
        answer = DIRECT.open(call, timeout=timeout_seconds)
    except urllib.error.HTTPError as refused:
        if 300 <= refused.code < 400:
            refused.close()
            # The new address is not given: it can hold a user and a password.
            doc = {"error": f"the runner answered {refused.code}, a redirect, and the step follows no redirect"}
        else:
            try:
                doc = json.loads(refused.read().decode("utf-8"))
            except ValueError:
                doc = {"error": f"the runner answered {refused.code} with no JSON"}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as problem:
        error = RunnerDidNotAnswer if retry_left(wait_until) else RuntimeError
        raise error("the requests were not made again for the link of this wait: the runner did not answer: "
                    + problem.__class__.__name__) from None
    else:
        with answer:
            # A body that cannot be read is an answer of the runner, so the retry does not run for it.
            try:
                doc = json.loads(answer.read().decode("utf-8"))
            except (ValueError, RecursionError, OSError, http.client.HTTPException) as problem:
                doc = {"error": f"the runner answered {answer.status} with no JSON: {problem.__class__.__name__}"}
    out = doc.get("output") if isinstance(doc, dict) else None
    if not isinstance(out, dict) or out.get("continue") is not True:
        why = (out or {}).get("messages") or [str((doc or {}).get("error", "no output"))[:300]]
        raise RuntimeError("the requests were not made again for the link of this wait: " + "; ".join(map(str, why)))
    return out


def deadline_at(wait_until):
    """The time of the deadline job, for the query of the call: wait_until, or DEADLINE_LEAD_SECONDS from now when that is
    later. So the end of the wait moves by those seconds at most."""
    try:
        end = datetime.strptime(wait_until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise RuntimeError("the wait_until of the first build is not a UTC time like 2026-12-05T09:01:00Z") from None
    soonest = datetime.now(timezone.utc) + timedelta(seconds=DEADLINE_LEAD_SECONDS)
    at = wait_until if end >= soonest else soonest.strftime("%Y-%m-%dT%H:%M:%SZ")
    return urllib.parse.quote(at, safe="")


def own_link(url, workspace, kind, job):
    """Whether url is the `kind` link (resume or cancel) of this job: its path ends in
    api/w/<workspace>/jobs_u/<kind>/<job>/0/<signature>. The id of the job anywhere else in the link does not count."""
    if not isinstance(url, str):
        return False
    parts = urllib.parse.urlsplit(url).path.split("/")
    return len(parts) >= 9 and parts[-8:-1] == ["api", "w", workspace, "jobs_u", kind, job, "0"] and parts[-1] != ""


def compared(entry):
    """An entry of the requests without the fields that may differ from the first build (FREE_FIELDS, FREE_REQUEST_FIELDS)."""
    kept = {k: v for k, v in entry.items() if k not in FREE_FIELDS}
    kept["request"] = {k: v for k, v in entry["request"].items() if k not in FREE_REQUEST_FIELDS}
    return kept


def fields_that_differ(again, before):
    """The fields of one request made again that are not those of the first build, such as request.created_at."""
    names = [k for k in sorted(set(again) | set(before)) if k != "request" and again.get(k, MISSING) != before.get(k, MISSING)]
    req, first_req = again["request"], before["request"]
    names += ["request." + k for k in sorted(set(req) | set(first_req)) if req.get(k, MISSING) != first_req.get(k, MISSING)]
    return ", ".join(json.dumps(name) for name in names)


def main(rebuild: str, first: str, runner_url: str, runner_key: str, timeout_seconds: int = 60, max_body_bytes: int = None):
    # Both come as one JSON text (workflow_flow.data), so that no collected string is an argument the worker could read as a reference
    # to a variable.
    rebuild, first = json.loads(rebuild), None if first is None else json.loads(first)
    workspace, job = os.environ["WM_WORKSPACE"], os.environ["WM_JOB_ID"]
    links = json.loads(windmill("GET", f"/api/w/{workspace}/jobs/resume_urls/{job}/0"))
    resume_url, cancel_url = links.get("resume"), links.get("cancel")
    if not (own_link(resume_url, workspace, "resume", job) and own_link(cancel_url, workspace, "cancel", job)):
        raise RuntimeError("Windmill gave no signed resume link and cancel link for the job of this wait")
    if "resume_url" in rebuild or "now" not in rebuild:
        raise RuntimeError("the input of the rebuild must hold the now of the first build and no resume_url")
    out = build_again(runner_url, runner_key, dict(rebuild, resume_url=resume_url), timeout_seconds,
                      first.get("wait_until") if isinstance(first, dict) else None, max_body_bytes)
    requests = out.get("requests")
    try:
        ids = sorted(r["request"]["request_id"] for r in requests)
        links_of = {r["request"]["resume_url"] for r in requests}
        again = {r["request"]["request_id"]: compared(r) for r in requests}
    except (KeyError, TypeError, AttributeError):
        raise RuntimeError("the requests made again are not a list of requests") from None
    try:
        first_ids = sorted(r["request"]["request_id"] for r in first["requests"])
        before = {r["request"]["request_id"]: compared(r) for r in first["requests"]}
    except (KeyError, TypeError, AttributeError):
        raise RuntimeError("the requests of the first build are not a list of requests") from None
    if ids != first_ids:
        raise RuntimeError("the requests made again are not the requests of the first build")
    # Each request against the first build's request of the same ID, so the order of the list does not count.
    for request_id in ids:
        if again[request_id] != before[request_id]:
            raise RuntimeError(f"the requests made again are not the requests of the first build: request {json.dumps(request_id)} "
                               f"differs in {fields_that_differ(again[request_id], before[request_id])}")
    if out.get("wait_until") != first["wait_until"]:
        raise RuntimeError("the requests made again end at another time than the wait_until of the first build")
    if links_of != {resume_url}:
        raise RuntimeError("the requests made again do not name the link of this wait")
    at = deadline_at(first["wait_until"])
    deadline = windmill("POST", f"/api/w/{workspace}/jobs/run/preview?scheduled_for={at}",
                        {"content": DEADLINE, "language": "python3", "args": {"cancel_url": cancel_url}})
    return {"resume_url": resume_url, "requests": requests, "wait_until": first["wait_until"],
            "approval_file": out.get("approval_file"), "deadline_job": deadline.strip().strip('"')}
