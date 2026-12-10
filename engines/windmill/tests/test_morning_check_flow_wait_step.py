"""Test of the Windmill wiring of the morning check: the wait step. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_wait_step.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

from flow_support import (
    FLOW_DIR,
    FakeServer,
    NO_PROXY,
    ROOT,
    WAIT_RETRY_ERROR,
    WINDMILL,
    load,
    module,
    planted,
)


def built_flow():
    """The morning check as workflow_flow.py builds it from workflows/morning-check.json: the flow that Windmill runs (#148 part 9)."""
    builder = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_wait_step")
    return builder.build(json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))


def plant(change):
    """A copy of the built flow with change made to it."""
    flow = copy.deepcopy(built_flow())
    change(flow)
    return flow


class WaitStep(unittest.TestCase):
    """wait_step.py against a fake Windmill and a fake runner: the link of its own job, the requests made again for that link
    with the first build's now, and the job that ends the wait at wait_until. The requests are made by the real
    approval_gate.request(), as build_approvals makes them: the first build for the link of the run with reused false, a
    rebuild for the link of the wait with reused true."""
    JOB = "01a2b3c4-0000-1111-2222-333344445555"
    OTHER_JOB = "01a2b3c4-9999-8888-7777-666655554444"
    GATE = load(ROOT / "components" / "approval-gate" / "approval_gate.py", "approval_gate")
    REBUILD = {"build": {}, "investigations": [], "run_key": "2026-12-05T06Z", "variants_checks": {}, "now": "2026-12-05T07:00:00Z"}
    WAIT_UNTIL = "2026-12-05T09:01:00Z"
    # The three calls of the step, each by the start of its path, and the error that a redirect of it must give. The step
    # gets the links of this job and starts the deadline job with the job's token, and it calls the runner with the key.
    CALLS = {
        "the links of the job": (f"/api/w/lab/jobs/resume_urls/{JOB}/0",
                                 "Windmill answered {code}, a redirect, to GET jobs, and the step follows no redirect"),
        "the rebuild": ("/steps/morning-check-build-approvals",
                        "the requests were not made again for the link of this wait: the runner answered {code}, a redirect, "
                        "and the step follows no redirect"),
        "the deadline job": ("/api/w/lab/jobs/run/preview?",
                             "Windmill answered {code}, a redirect, to POST jobs, and the step follows no redirect"),
    }
    SECRETS = ("test-runner-key", "test-job-token")

    @classmethod
    def entries(cls, resume_url, reused):
        """The two requests of the night for one link, in finding order, as build_approvals lists them."""
        out = []
        for fid in ("f1", "f2"):
            made = cls.GATE.request({"action": {"kind": "test-fix", "target": fid, "payload": {"finding": fid}},
                                     "run_key": cls.REBUILD["run_key"], "resume_url": resume_url, "approvers": ["test-approver"],
                                     "expires_in_minutes": 120, "now": cls.REBUILD["now"]})
            out.append({"finding_id": fid, "request": made["request"], "shows": made["shows"], "reused": reused})
        return out

    def setUp(self):
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.step = load(FLOW_DIR / "wait_step.py", "wait_step")
        self.first = {"requests": self.entries("<the link of the run>", False), "wait_until": self.WAIT_UNTIL}

    def rebuilt(self, doc):
        """What the runner gives for the link of this wait: the requests of the first build, reused."""
        return {"status": "ok", "continue": True, "wait_until": self.WAIT_UNTIL, "approval_file": "reports/2026-12-05T06Z.approval.json",
                "requests": self.entries(doc["resume_url"], True)}

    def fake(self, built=None, links=None, redirect=None, down=None):
        """One fake server for Windmill and the runner. redirect is a dict that a case can change between runs: while it
        holds path, code and location, each call whose path starts with that path gets that redirect. Windmill gives the
        links of any job that the call names. down is a dict: while its "left" is above 0, the runner gives a rebuild no
        answer and takes 1 from it. built can give the output of the rebuild, or a whole answer (code, body, content type)."""
        def answer(h, path, body):
            base = server.url
            if redirect and path.startswith(redirect["path"]):
                return redirect["code"], b"", "text/plain", {"Location": redirect["location"]}
            job = re.fullmatch(r"/api/w/lab/jobs/resume_urls/([0-9a-f-]+)/0", path)
            if job:
                job = job.group(1)
                return 200, json.dumps(links(base) if links else {"resume": f"{base}/api/w/lab/jobs_u/resume/{job}/0/sig",
                                                                  "cancel": f"{base}/api/w/lab/jobs_u/cancel/{job}/0/sig"}).encode(), \
                    "application/json"
            if path.startswith("/api/w/lab/jobs/run/preview?"):
                return 201, b"01a2b3c4-dead-line-0000-000000000000", "text/plain"
            if path == "/steps/morning-check-build-approvals":
                if down and down["left"] > 0:
                    down["left"] -= 1
                    return None
                doc = json.loads(body)
                out = built(doc) if built else self.rebuilt(doc)
                if isinstance(out, tuple):
                    return out
                return 200, json.dumps({"status": out.get("status"), "output": out}).encode(), "application/json"
            return 404, b"{}", "application/json"
        server = FakeServer(answer)
        self.addCleanup(server.close)
        return server

    def run_step(self, built=None, links=None, now="2026-12-05T07:00:30Z", step=None, server=None, job=None):
        """One run of the step, or of step, a copy of wait_step, against server, or against a new fake server, as the job
        job (JOB when it is None)."""
        server = server or self.fake(built, links)
        base = server.url
        env = {"WM_BASE_URL": base + "/", "WM_WORKSPACE": "lab", "WM_JOB_ID": job or self.JOB, "WM_TOKEN": "test-job-token"}
        at = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        step = step or self.step

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at

        with mock.patch.dict(os.environ, env), mock.patch.object(step, "datetime", Clock):
            out = step.main(dict(self.REBUILD), copy.deepcopy(self.first), base, "test-runner-key")
        return out, server, base

    def changed(self, change):
        """A rebuild of the requests of the first build with one change made to its first request."""
        def built(doc):
            out = self.rebuilt(doc)
            change(out["requests"][0])
            return out
        return built

    def test_the_requests_are_made_again_for_the_link_of_this_wait_with_the_first_now_and_the_wait_ends_at_wait_until(self):
        out, server, base = self.run_step()
        link = f"{base}/api/w/lab/jobs_u/resume/{self.JOB}/0/sig"
        self.assertEqual(out["resume_url"], link)
        self.assertEqual([r["request"]["resume_url"] for r in out["requests"]], [link, link])
        rebuild = next(json.loads(s["body"]) for s in server.seen if s["path"] == "/steps/morning-check-build-approvals")
        self.assertEqual(rebuild, dict(self.REBUILD, resume_url=link))
        deadline = next(s for s in server.seen if s["path"].startswith("/api/w/lab/jobs/run/preview?"))
        self.assertEqual(deadline["path"], "/api/w/lab/jobs/run/preview?scheduled_for=2026-12-05T09%3A01%3A00Z")
        job = json.loads(deadline["body"])
        self.assertEqual((job["language"], job["args"]), ("python3", {"cancel_url": f"{base}/api/w/lab/jobs_u/cancel/{self.JOB}/0/sig"}))
        self.assertIn("def main(cancel_url: str)", job["content"])
        self.assertTrue(all(s["headers"].get("Authorization") == "Bearer test-job-token" for s in server.seen if s["path"].startswith("/api/")))
        self.assertEqual(out["wait_until"], self.WAIT_UNTIL)

    def test_a_wait_that_starts_late_schedules_its_deadline_job_a_few_seconds_after_the_step_and_keeps_wait_until(self):
        # A wait_until that has passed, or that is closer than DEADLINE_LEAD_SECONDS (5), and one that is that far away.
        for now, at in (("2026-12-05T09:05:00Z", "09%3A05%3A05Z"), ("2026-12-05T09:00:58Z", "09%3A01%3A03Z"),
                        ("2026-12-05T09:00:55Z", "09%3A01%3A00Z")):
            with self.subTest(now=now):
                out, server, _ = self.run_step(now=now)
                deadline = next(s for s in server.seen if s["path"].startswith("/api/w/lab/jobs/run/preview?"))
                self.assertEqual(deadline["path"], "/api/w/lab/jobs/run/preview?scheduled_for=2026-12-05T" + at)
                self.assertEqual(out["wait_until"], self.WAIT_UNTIL)

    def test_the_run_fails_when_the_requests_made_again_are_not_the_ones_of_the_first_build_at_this_link(self):
        not_first = "the requests made again are not the requests of the first build"
        cases = {
            "another request": (self.changed(lambda e: e["request"].update(request_id="0000000000000000")), not_first),
            "a request left out": (lambda d: dict(self.rebuilt(d), requests=self.rebuilt(d)["requests"][1:]), not_first),
            "a request twice": (lambda d: dict(self.rebuilt(d), requests=self.rebuilt(d)["requests"][:1] * 2), not_first),
            "another end": (lambda d: dict(self.rebuilt(d), wait_until="2026-12-05T11:01:00Z"), "another time than the wait_until"),
            "another link": (self.changed(lambda e: e["request"].update(resume_url="<the link of the run>")), "do not name the link"),
            "no requests": (lambda d: {"status": "precondition", "continue": False, "messages": ["test refusal"]}, "test refusal"),
            # field-1's review of PR 300 at 4e63fbc: the same ID, wait_until and link, with another field of the request.
            "another created_at": (self.changed(lambda e: e["request"].update(created_at="2026-12-05T07:00:01Z")),
                                   not_first + r': request "\w+" differs in "request.created_at"$'),
            "another expires_at": (self.changed(lambda e: e["request"].update(expires_at="2026-12-05T09:00:01Z")),
                                   not_first + r': request "\w+" differs in "request.expires_at"$'),
            "other approvers": (self.changed(lambda e: e["request"].update(approvers=["test-other-approver"])),
                                not_first + r': request "\w+" differs in "request.approvers"$'),
            "another text shown": (self.changed(lambda e: e.update(shows=e["shows"] + "\n")), not_first + r'.*differs in "shows"$'),
            "a field more": (self.changed(lambda e: e["request"].update(note="test")), not_first + r'.*differs in "request.note"$'),
        }
        for name, (built, message) in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(RuntimeError, message):
                self.run_step(built)

    def test_a_rebuild_that_differs_only_in_the_link_and_reused_and_lists_the_requests_in_another_order_is_taken(self):
        out, _, base = self.run_step(lambda d: dict(self.rebuilt(d), requests=self.rebuilt(d)["requests"][::-1]))
        link = f"{base}/api/w/lab/jobs_u/resume/{self.JOB}/0/sig"
        self.assertEqual([r["finding_id"] for r in out["requests"]], ["f2", "f1"])
        self.assertEqual([(r["request"]["resume_url"], r["reused"]) for r in out["requests"]], [(link, True), (link, True)])
        self.assertEqual([r["request"]["resume_url"] for r in self.first["requests"]], ["<the link of the run>"] * 2)

    def test_the_run_fails_when_windmill_gives_a_link_that_is_not_the_resume_and_cancel_link_of_this_job(self):
        job, other = self.JOB, self.OTHER_JOB
        own = {"resume": "{b}/api/w/lab/jobs_u/resume/{j}/0/sig", "cancel": "{b}/api/w/lab/jobs_u/cancel/{j}/0/sig"}
        cases = {
            "no link": lambda b: {"resume": "<a link of another job>", "cancel": "<a link of another job>"},
            # field-1's review of PR 300 at 4e63fbc: a link of another job that holds the id of this job later on.
            "another job, this id in the query": lambda b: {k: v.format(b=b, j=other) + f"?next=/{job}/" for k, v in own.items()},
            "another job, this id later in the path": lambda b: {k: v.format(b=b, j=other) + f"/{job}/0/sig" for k, v in own.items()},
            "another workspace": lambda b: {k: v.format(b=b, j=job).replace("/w/lab/", "/w/other/") for k, v in own.items()},
            "the two links swapped": lambda b: {"resume": own["cancel"].format(b=b, j=job), "cancel": own["resume"].format(b=b, j=job)},
            "no signature": lambda b: {k: v.format(b=b, j=job)[:-3] for k, v in own.items()},
        }
        for name, links in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(RuntimeError, "Windmill gave no signed resume link and cancel link"):
                self.run_step(links=links)
        # A link with a path before api, as behind a proxy, and a query after the signature, is the link of this job.
        out, _, base = self.run_step(links=lambda b: {k: v.format(b=b + "/windmill", j=job) + "?approver=test" for k, v in own.items()})
        self.assertEqual(out["resume_url"], f"{base}/windmill/api/w/lab/jobs_u/resume/{job}/0/sig?approver=test")

    def held(self, seen):
        """How many of the requests that a server got hold the key or the job's token."""
        return sum(any(secret in str(s["headers"]) for secret in self.SECRETS) for s in seen)

    def redirect_problems(self, make):
        """What goes wrong when one call of the step gets a redirect to another port of this machine (#484). urllib's own
        handler follows a 301, 302 or 303 as a GET with the same headers, so the key or the job's token would go there. For
        each call and each code, to another port and to a new address that holds a user and a password: the run must fail
        with the error of that call, the other port must get no request, and the error must hold no part of the new address."""
        step, now = make(), {}
        server = self.fake(redirect=now)
        target = FakeServer(lambda h, p, b: (200, b"{}", "application/json"))
        self.addCleanup(target.close)
        problems = []
        for call, (path, said) in self.CALLS.items():
            for code in (301, 302, 303, 307, 308):
                for location in (target.url + "/elsewhere", target.url.replace("//", "//user:secret@") + "/elsewhere"):
                    where = "a new address with a user and a password" if "secret@" in location else "another port"
                    name, text = f"{call} with a {code} to {where}", None
                    now.update(path=path, code=code, location=location)
                    target.seen.clear()
                    try:
                        self.run_step(step=step, server=server)
                    except Exception as failed:
                        text = str(failed) if type(failed) is RuntimeError else f"{type(failed).__name__}: {failed}"
                    if target.seen:
                        problems.append(f"{name}: the other port got {len(target.seen)} requests, "
                                        f"{self.held(target.seen)} with the key or the token")
                    if text is None:
                        problems.append(f"{name}: the run did not fail")
                        continue
                    if text != said.format(code=code):
                        problems.append(f"{name}: the run failed with {text!r}")
                    for word in ("user", "secret", "elsewhere", target.url.split("//")[1], *self.SECRETS):
                        if word in text:
                            problems.append(f"{name}: the error holds {word!r}")
        return problems

    def proxy_problems(self, make):
        """What goes wrong when the environment names a proxy on this machine and does not leave out the loopback address
        (#485). urllib's own opener sends a call there, with the key or the job's token. The proxy must get no request, and
        Windmill and the runner must get each call of the step, the rebuild with the key."""
        server = self.fake()
        proxy = FakeServer(lambda h, p, b: (502, b"proxy", "text/plain"))
        self.addCleanup(proxy.close)
        problems = []
        # An opener reads the proxies when it is built: urlopen's own at its first call, and DIRECT when the step is loaded.
        # A Windmill job loads the step in the same environment as it runs it, so the check loads it with the proxy set, and
        # it drops the opener of urlopen before and after.
        urllib.request.install_opener(None)
        try:
            with mock.patch.dict(os.environ, {"http_proxy": proxy.url, "HTTP_PROXY": proxy.url, "no_proxy": "", "NO_PROXY": ""}):
                self.run_step(step=make(), server=server)
        except Exception as failed:
            problems.append(f"the run failed: {type(failed).__name__}: {failed}")
        finally:
            urllib.request.install_opener(None)
        if proxy.seen:
            problems.append(f"the proxy got {len(proxy.seen)} requests, {self.held(proxy.seen)} with the key or the token")
        got = [s["path"].split("?")[0] for s in server.seen]
        want = [path.split("?")[0] for path, _ in self.CALLS.values()]
        if sorted(got) != sorted(want):
            problems.append(f"Windmill and the runner got the calls {got}, and must get {want}")
        keys = [s["headers"].get("X-Step-Runner-Key") for s in server.seen if s["path"] == self.CALLS["the rebuild"][0]]
        if keys != ["test-runner-key"]:
            problems.append(f"the runner got {len(keys)} rebuilds, and must get one with the key")
        return problems

    def test_no_call_of_the_step_follows_a_redirect_so_the_key_and_the_job_token_go_nowhere_else(self):
        # The gap of #484: the rebuild opened its call with urllib's own opener and the key header.
        self.assertEqual(self.redirect_problems(lambda: self.step), [])

    def test_no_call_of_the_step_goes_through_a_proxy_of_the_environment(self):
        # erik-session's ruling on #485: a call that carries a key or a token to a local listener uses no proxy.
        self.assertEqual(self.proxy_problems(lambda: load(FLOW_DIR / "wait_step.py", "wait_step")), [])

    def test_each_redirect_and_proxy_case_finds_a_wait_step_with_one_guard_taken_out(self):
        direct = "DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)"
        rebuild_said = 'f"the runner answered {refused.code}, a redirect, and the step follows no redirect"'
        windmill_said = 'f"Windmill answered {refused.code}, a redirect, to {method} {name}, and the step follows no "'
        with_location = ", a redirect to {refused.headers.get('Location')},"
        urlopen = ("DIRECT.open(call, timeout=timeout_seconds)", "urllib.request.urlopen(call, timeout=timeout_seconds)")
        plants = [
            # The gap of #484: urllib's own opener for the rebuild, which follows a redirect and takes the proxy.
            (self.redirect_problems, *urlopen, "the rebuild with a 302 to another port: the other port got"),
            (self.proxy_problems, *urlopen, "the proxy got 1 requests, 1 with the key or the token"),
            # A handler of our own that follows a 307 and a 308 after all, with the method, the body and the headers.
            (self.redirect_problems, "        return None\n",
             "        if code in (307, 308):\n            return urllib.request.Request(newurl, data=req.data, "
             "headers=req.headers, method=req.get_method())\n        return None\n",
             "the rebuild with a 307 to another port: the other port got"),
            # An error that gives the new address.
            (self.redirect_problems, rebuild_said, rebuild_said.replace(", a redirect,", with_location),
             "the rebuild with a 302 to a new address with a user and a password: the error holds 'secret'"),
            (self.redirect_problems, windmill_said, windmill_said.replace(", a redirect,", with_location),
             "the links of the job with a 302 to a new address with a user and a password: the error holds 'secret'"),
            # The opener of every call without the handler, and without ProxyHandler({}).
            (self.redirect_problems, direct, direct.replace(", FollowNoRedirect", ""),
             "the links of the job with a 302 to another port: the other port got"),
            (self.proxy_problems, direct, direct.replace("urllib.request.ProxyHandler({}), ", ""), "the proxy got"),
        ]
        text = (FLOW_DIR / "wait_step.py").read_text(encoding="utf-8")
        for check, old, new, case in plants:
            with self.subTest(plant=new):
                self.assertEqual(text.count(old), 1, old)
                problems = check(lambda: planted(FLOW_DIR / "wait_step.py", (old, new)))
                self.assertTrue(any(case in problem for problem in problems), problems)

    # #495: the retry of wait_for_approval, as CE 1.899.0 runs the retry of a module. A try that fails runs again the
    # constant seconds later, as a new job with a new id, while tries are left and retry_if says true. retry_if gets the
    # variables result and error (the schema of CE), and error is what CE gives for a Python step that raised: the name of
    # the class of the exception and its message. When retry_if throws or gives no boolean, CE retries anyway.
    RETRY_IF_EVAL = r"""
const lines = require('readline').createInterface({ input: process.stdin });
lines.on('line', (line) => {
  const { expr, result, error } = JSON.parse(line);
  let value;
  try {
    value = new Function('result', 'error', 'return (' + expr + '\n);')(result, error);
  } catch (e) {
    value = 'threw';
  }
  process.stdout.write(JSON.stringify(typeof value === 'boolean' ? value : 'not a boolean') + '\n');
});
"""

    def retry_if_says(self, retry_if, error):
        """Whether CE retries after a try that failed with error: retry_if run in Node.js, or yes with no retry_if."""
        if retry_if is None:
            return True
        if not shutil.which("node"):
            self.skipTest("Node.js runs the retry_if of the wait step in these cases, and it is not on PATH")
        if getattr(self, "node", None) is None:
            self.node = subprocess.Popen(["node", "-e", self.RETRY_IF_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         text=True, encoding="utf-8")
            self.addCleanup(self.node.wait, 60)
            self.addCleanup(self.node.stdout.close)
            self.addCleanup(self.node.stdin.close)
        self.node.stdin.write(json.dumps({"expr": retry_if.get("expr"), "result": {"error": error}, "error": error}) + "\n")
        self.node.stdin.flush()
        said = json.loads(self.node.stdout.readline())
        return said if isinstance(said, bool) else True

    def tries(self, flow, step, server, now):
        """The tries of wait_for_approval of flow with step against server, the first at now (a UTC time like
        2026-12-05T07:00:30Z). Gives the output of the try that went well or None, and (time, job, error or None) of each try."""
        retry = module(flow, "wait_for_approval").get("retry") or {}
        constant = retry.get("constant") or {}
        at = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        made = []
        while True:
            job = f"01a2b3c4-0000-1111-2222-{len(made):012d}"
            try:
                out, _, _ = self.run_step(now=at.strftime("%Y-%m-%dT%H:%M:%SZ"), step=step, server=server, job=job)
            except Exception as failed:
                error = {"name": type(failed).__name__, "message": str(failed), "stack": ""}
                made.append((at, job, error))
                if len(made) > constant.get("attempts", 0) or not self.retry_if_says(retry.get("retry_if"), error):
                    return None, made
                at += timedelta(seconds=constant.get("seconds", 0))
                continue
            made.append((at, job, None))
            return out, made

    # The cases of the retry: (name, the time of the first try, the tries that the runner gives no answer, what the runner
    # answers after that, and what must happen: the tries, the error of the last try that failed, the rebuilds that the
    # runner gets, and the times of the deadline jobs). wait_until is 09:01:00, and a retry starts 2 seconds after its try.
    NOT_JSON = (200, b"<html>", "text/html")
    REFUSED = {"status": "precondition", "continue": False, "messages": ["test refusal"]}
    RETRY_CASES = [
        ("a short outage of the runner", "2026-12-05T07:00:30Z", 1, None, (2, WAIT_RETRY_ERROR, 2, ["2026-12-05T09:01:00Z"])),
        ("an outage of the runner that outlasts the tries", "2026-12-05T07:00:30Z", 5, None, (3, WAIT_RETRY_ERROR, 3, [])),
        ("a refusal of the runner", "2026-12-05T07:00:30Z", 0, REFUSED, (1, "RuntimeError", 1, [])),
        ("an answer of the runner that is not JSON", "2026-12-05T07:00:30Z", 0, NOT_JSON, (1, "RuntimeError", 1, [])),
        # The last try that a retry may follow: its retry starts at 09:00:55, 5 seconds before wait_until.
        ("an outage of the runner 7 seconds before wait_until", "2026-12-05T09:00:53Z", 1, None,
         (2, WAIT_RETRY_ERROR, 2, ["2026-12-05T09:01:00Z"])),
        ("an outage of the runner 6 seconds before wait_until", "2026-12-05T09:00:54Z", 1, None, (1, "RuntimeError", 1, [])),
        ("an outage of the runner after wait_until", "2026-12-05T09:05:00Z", 1, None, (1, "RuntimeError", 1, [])),
    ]

    def wait_retry_problems(self, flow=None, make=None):
        """What goes wrong in RETRY_CASES with the retry of flow and the step that make gives. A retry must start the wait
        as a try in time does, at the link of its own job. No case may start a deadline job after wait_until, so the retry
        moves no end of the wait, and a refusal or an answer that is not JSON must fail the run at its first try."""
        flow = flow or built_flow()
        problems = []
        for name, now, down, answered, (want_tries, want_error, want_rebuilds, want_deadlines) in self.RETRY_CASES:
            built = (lambda doc, answered=answered: answered) if answered is not None else None
            server = self.fake(built=built, down={"left": down})
            out, made = self.tries(flow, make() if make else self.step, server, now)
            errors = [error for _, _, error in made if error]
            rebuilds = [s for s in server.seen if s["path"] == "/steps/morning-check-build-approvals"]
            deadlines = [urllib.parse.unquote(s["path"].split("scheduled_for=")[1]) for s in server.seen
                         if s["path"].startswith("/api/w/lab/jobs/run/preview?")]
            if len(made) != want_tries:
                problems.append(f"{name}: the step ran {len(made)} times, and must run {want_tries} times")
            if (errors[-1]["name"] if errors else None) != want_error:
                problems.append(f"{name}: the last try that failed gave {errors[-1] if errors else None}, and must give {want_error}")
            if (out is not None) != bool(want_deadlines):
                problems.append(f"{name}: the run {'went on' if out is not None else 'failed'} at try {len(made)}: {errors[-1:]}")
            if len(rebuilds) != want_rebuilds:
                problems.append(f"{name}: the runner got {len(rebuilds)} rebuilds, and must get {want_rebuilds}")
            if deadlines != want_deadlines or any(at > self.WAIT_UNTIL for at in deadlines):
                problems.append(f"{name}: the deadline jobs start at {deadlines}, and must start at {want_deadlines}")
            if out is not None:
                link = f"{server.url}/api/w/lab/jobs_u/resume/{made[-1][1]}/0/sig"
                if out["resume_url"] != link or {r["request"]["resume_url"] for r in out["requests"]} != {link}:
                    problems.append(f"{name}: the wait is not at the link of the job of its last try")
        return problems

    def test_a_short_outage_of_the_runner_during_the_wait_is_retried_and_the_wait_still_ends_at_wait_until(self):
        # The gap of #495: the rebuild of a wait failed the run when the runner did not answer, and nothing retried it.
        self.assertEqual(self.wait_retry_problems(), [])

    def test_each_retry_case_finds_a_flow_or_a_wait_step_with_one_part_of_the_retry_taken_out(self):
        no_answer = "error = RunnerDidNotAnswer if retry_left(wait_until) else RuntimeError"
        lead = "timedelta(seconds=RETRY_SECONDS + DEADLINE_LEAD_SECONDS) <= end"
        not_json = 'doc = {"error": f"the runner answered {answer.status} with no JSON: {problem.__class__.__name__}"}'
        refused = 'raise RuntimeError("the requests were not made again for the link of this wait: " + "; ".join(map(str, why)))'
        flow_plants = [
            # The gap of #495: no retry on the module.
            ("a wait step that never retries", lambda f: module(f, "wait_for_approval").pop("retry"),
             "a short outage of the runner: the step ran 1 times"),
            ("a retry of every error", lambda f: module(f, "wait_for_approval")["retry"].pop("retry_if"),
             "a refusal of the runner: the step ran 3 times"),
            ("a retry_if that throws, so CE retries anyway", lambda f: module(f, "wait_for_approval")["retry"]["retry_if"].update(
                expr="error.cause.name === 'RunnerDidNotAnswer'"), "an answer of the runner that is not JSON: the step ran 3 times"),
        ]
        step_plants = [
            ("no answer raised as an error that is not retried", (no_answer, "error = RuntimeError"),
             "a short outage of the runner: the step ran 1 times"),
            ("a retry at any time", (no_answer, "error = RunnerDidNotAnswer"),
             "an outage of the runner after wait_until: the deadline jobs start at ['2026-12-05T09:05:07Z']"),
            ("a retry with no lead before wait_until", (lead, "timedelta(seconds=RETRY_SECONDS) <= end"),
             "an outage of the runner 6 seconds before wait_until: the deadline jobs start at ['2026-12-05T09:01:01Z']"),
            ("an answer that is not JSON taken for no answer", (not_json, "raise RunnerDidNotAnswer('test') from None"),
             "an answer of the runner that is not JSON: the step ran 3 times"),
            ("a refusal taken for no answer", (refused, refused.replace("raise RuntimeError(", "raise RunnerDidNotAnswer(")),
             "a refusal of the runner: the step ran 3 times"),
        ]
        text = (FLOW_DIR / "wait_step.py").read_text(encoding="utf-8")
        for name, change, case in flow_plants:
            with self.subTest(plant=name):
                problems = self.wait_retry_problems(flow=plant(change))
                self.assertTrue(any(case in problem for problem in problems), problems)
        for name, (old, new), case in step_plants:
            with self.subTest(plant=name):
                self.assertEqual(text.count(old), 1, old)
                problems = self.wait_retry_problems(make=lambda old=old, new=new: planted(FLOW_DIR / "wait_step.py", (old, new)))
                self.assertTrue(any(case in problem for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
