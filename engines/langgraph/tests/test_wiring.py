"""Offline cases of the graph's branches and of what it passes on: `python engines/langgraph/tests/test_wiring.py`.

It starts the real step runner with the test steps file, the test nights and the helpers of tests/test_offline.py and
tests/test_checkpoints.py, in a temporary folder of its own, and runs each command of interpreter.py on
workflows/morning-check.json as a separate process. A test proxy in front of the runner changes the runner's answer of one step, in the shape that
engines/step-runner/step_runner.py gives (its own top_level works out the status and continue). It prints one FLAG line
for each case and exits 1 if one fails:
- gate-error-finding: one server's gate answers `error` (its call drops) and the other server has findings. The real
  build step answers `status` error with continue true, the runner answers continue false at the top, and the graph
  investigates each finding of the step's output, as n8n's "Any finding?" and Windmill's any_finding read
  `output.continue`.
- build-stops: the build step's answer goes on only when the step exited 0 with an output object that has a status
  word and continue the boolean true. A crash (no JSON), a timeout (504), a dropped call (no output), an output that is
  not an object (a list, the string "true"), the real output with continue "true" or 1, the real output with exit code
  1 and the real output with no status word (each as the runner answers it, with a null output, and as an answer that
  keeps the output, which only the checks of goes_on stop) each run no investigation, and the report is written with
  none. Each ends the run incomplete (#418), the three that keep the real output with status ok (continue "true",
  continue 1, exit code 1 kept) included: write_report.py reads them as incomplete because the build answer did not
  go on (#431).
- variants-error-input: the investigations of one kind of finding crash and another finding has a variants input. The
  real variants-input step answers `status` error with continue true, and query-variants runs for that input, as n8n's
  "Any variants input?" and Windmill's read `output.continue`. The real build-approvals step then answers `error` with
  continue true and one request, and the run waits for approval, as n8n's "Any approval?" reads `output.continue`.
- approvals-stops: the approvals branch reads the same way: the real answer of build-approvals with exit code 1, and an
  output that is not an object, end the run with no wait for approval.
- server-list-failed: a `list_servers` that fails, and one that lists no servers, are the stand-in server
  '(server list)' with a gate `error`, as n8n and Windmill, so the real build step answers `error` with Lite's message.
- decide-gets-verified-claims: decide gets the `jti` of the token that check-resume verified, not the one in the
  approval file.
- dropped-check-resume-keeps-wait: a dropped check-resume call keeps the wait and decide does not run; the same answer
  then ends the wait.
- lite-token-in-no-file: the Lite token (LITE_MCP_TOKEN) reaches the test Lite and is in no file the run writes.
- history-after-approvals: build_approvals runs before finding_history, as in n8n.
- no-number-check-on-stop: when check-input answers continue false, number-check does not run.
- number-check-on-error-input: a check-input output of `error` with continue true at exit 0 (continue false at the top)
  runs number-check, as n8n's "Number check possible?" reads `output.continue`.
- fix-tests-on-error-decide: a decide output of `error` with continue true at exit 0 (continue false at the top) runs
  fix-test for each approved entry, as n8n's "Any approved?" reads `output.continue`.
- stops-read-output: the six stops that end the run (run window, the ledger start and the ledger restart of a pick-up,
  the report write, the finish of the run, the fixes write) go on when their step's output is `error` with continue true
  at exit 0 (continue false at the top), as n8n's "Window set?", "Run started?", "Report written?", "Run finished?" and
  "Fixes written?" read `output.continue`.
- fix-tests-stop-on-decide: decide's real output with continue false and its approved list kept runs no fix-test, though
  build-approvals answered continue true: the fix tests read decide's own answer, as n8n's "Any approved?".
- number-check-exit-one-kept: check-input's real output of continue true, kept at exit code 1, runs no number-check: the
  guard reads goes_on, not `output.continue` alone.
- stops-read-continue-true: the six stops stop when their step's output says continue "true" (a string) or 1 at exit 0,
  which the runner keeps, as n8n's `$json.output?.continue === true` does; the report write still finishes the run as
  failed.
- finish-status (#418): finish_run sends succeeded on a clean night and when the report write's output says
  findings_complete true, and incomplete when it says false, null, "true" or 1 or leaves it out, as n8n's
  `output?.findings_complete === true`. A pick-up whose write answers already_done with findings_complete false ends
  incomplete. A write that did not go on sends failed only, with findings_complete false or true (a failed write on
  a complete night).
"""

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline as t  # noqa: E402
import test_checkpoints as c  # noqa: E402

sys.path.insert(0, str(t.ROOT / "engines" / "step-runner"))
import step_runner as sr  # noqa: E402

# Nights of this file, oldest first; its temporary folder is its own.
OURS = {"wra": "2026-10-01T06:00:00Z", "wrb": "2026-10-02T06:00:00Z", "wrc": "2026-10-03T06:00:00Z",
        "wrd": "2026-10-04T06:00:00Z", "wre": "2026-10-05T06:00:00Z", "wrf": "2026-10-06T06:00:00Z",
        "wrg": "2026-10-07T06:00:00Z", "wrh": "2026-10-08T06:00:00Z", "wri": "2026-10-09T06:00:00Z",
        "wrj": "2026-10-10T06:00:00Z", "wrk": "2026-10-11T06:00:00Z", "wrl": "2026-10-12T06:00:00Z",
        "wrm": "2026-10-13T06:00:00Z", "wrn": "2026-10-14T06:00:00Z", "wro": "2026-10-15T06:00:00Z",
        "wrp": "2026-10-16T06:00:00Z", "wrq": "2026-10-17T06:00:00Z", "wrr": "2026-10-18T06:00:00Z",
        "wrs": "2026-10-19T06:00:00Z", "wrt": "2026-10-20T06:00:00Z", "wru": "2026-10-21T06:00:00Z",
        "wrv": "2026-10-22T06:00:00Z", "wrw": "2026-10-23T06:00:00Z", "wrx": "2026-10-24T06:00:00Z",
        "wry": "2026-10-25T06:00:00Z", "wrz": "2026-10-26T06:00:00Z", "wsa": "2026-10-27T06:00:00Z",
        "wsb": "2026-10-28T06:00:00Z", "wsc": "2026-10-29T06:00:00Z", "wsd": "2026-10-30T06:00:00Z",
        "wse": "2026-10-31T06:00:00Z", "wsf": "2026-11-01T06:00:00Z", "wsr": "2026-11-09T06:00:00Z",
        "wsg": "2026-11-10T06:00:00Z", "wsh": "2026-11-11T06:00:00Z", "wsi": "2026-11-12T06:00:00Z",
        "wsj": "2026-11-13T06:00:00Z", "wsk": "2026-11-14T06:00:00Z", "wsl": "2026-11-15T06:00:00Z",
        "wsm": "2026-11-16T06:00:00Z", "wsn": "2026-11-17T06:00:00Z", "wso": "2026-11-18T06:00:00Z",
        "wsp": "2026-11-19T06:00:00Z", "wsq": "2026-11-20T06:00:00Z",
        "wfa": "2026-11-21T06:00:00Z", "wfb": "2026-11-22T06:00:00Z", "wfc": "2026-11-23T06:00:00Z",
        "wfd": "2026-11-24T06:00:00Z", "wfe": "2026-11-25T06:00:00Z", "wff": "2026-11-26T06:00:00Z",
        "wfg": "2026-11-27T06:00:00Z", "wfh": "2026-11-28T06:00:00Z", "wfi": "2026-11-29T06:00:00Z",
        "wfj": "2026-11-30T06:00:00Z", "wfk": "2026-12-01T06:00:00Z",
        "wfl": "2026-12-02T06:00:00Z"}
c.MINE.update(OURS)
t.NIGHTS.update(OURS)
BUILD = "morning-check-build-findings"
TOKEN = "test-lite-token-" + "7f3a9c"


def doc(exit_code, output, kept=False):
    """The runner's 200 answer for a step that exited with exit_code and wrote output, as run_step gives it: the output is
    null when it says continue true and the exit code is not 0 or the status is not a status word (#320). kept=True
    keeps that output, the answer that only the exit-code and status-word checks of goes_on stop."""
    status, cont, reason = sr.top_level(exit_code, output)
    if not kept and isinstance(output, dict) and output.get("continue") is True and (
            exit_code != 0 or output.get("status") not in sr.STATUS_WORDS):
        output = None
    d = {"status": status, "continue": cont, "exit_code": exit_code, "output": output, "stderr_tail": ""}
    if reason:
        d["error"] = reason
    return d


class Answers(http.server.BaseHTTPRequestHandler):
    """A test proxy in front of the runner. A call of a step in `self.server.change` goes to the runner, and the runner's
    (code, answer) goes through that function: it gives a new (code, answer), or None to close the call before any answer
    (a drop). Every other call passes unchanged."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        step = self.path.rsplit("/", 1)[-1]
        self.server.seen[step] = self.server.seen.get(step, 0) + 1
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.target}{self.path}", raw, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Step-Runner-Key": self.headers.get("X-Step-Runner-Key", "")})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                code, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        if step in self.server.change:
            changed = self.server.change[step](code, json.loads(body), json.loads(raw or b"null"))
            if changed is None:
                self.close_connection = True
                return
            code, body = changed[0], json.dumps(changed[1]).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def proxy(port, change):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers)
    srv.target, srv.change, srv.seen = port, change, {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def night(d, port, thread, change=None, drops=None, lite_url=None):
    """One `run` of the night through a proxy: (rc, state, stderr, new calls, proxy seen)."""
    if drops is not None:
        p = t.DropProxy(port)
        p.drops = drops
        via, seen = p.port, p.seen
    else:
        p = proxy(port, change or {})
        via, seen = p.server_address[1], p.seen
    n = len(t.calls(d))
    try:
        rc, st, err = c.command(d, via, "run", "--thread", thread, lite_url=lite_url)
    finally:
        if drops is None:
            p.shutdown()
    return rc, st, err, t.calls(d)[n:], seen


def gate_error_finding(d, port):
    """Finding 1 of #314: one gate error and one finding on the other server."""
    rc, st, err, new, seen = night(d, port, "wra", drops={"collection-health-gate": 1})
    built = [x for x in new if x["step"] == BUILD]
    out = (built[0]["answer"] or {}) if built else {}
    ids = [f.get("id") for f in out.get("findings") or []]
    writes = [x for x in new if x["step"] == "morning-check-write-report-with-ledger"]
    top = (writes[0]["body"] or {}).get("build") or {} if writes else {}
    inv = [((x["body"] or {}).get("finding") or {}).get("id") for x in new if x["step"] == "morning-check-check-input"]
    shape = (out.get("status") == "error" and out.get("continue") is True and bool(ids) and built[0].get("exit") == 0
             and top.get("status") == "error" and top.get("continue") is False and top.get("exit_code") == 0)
    ok = (rc == 0 and seen.get("collection-health-gate") == 2 and shape and inv == ids
          and t.steps_of(new).count("investigation-step") == len(ids))
    print(f"FLAG gate-error-finding {'PASS' if ok else 'FAIL'}: rc={rc} shape={shape} output=({out.get('status')}, "
          f"{out.get('continue')}) top=({top.get('status')}, {top.get('continue')}) findings={ids} investigated={inv} "
          f"st={json.dumps(st)[:100]!r} err={err[-120:]!r}")
    return ok


def build_stops(d, port):
    """The safety side of finding 1: every answer of the build step that is not an output object with continue the
    boolean true runs no investigation."""
    timeout = {"status": "error", "continue": False, "exit_code": None, "output": None, "stderr_tail": "",
               "error": f"step {BUILD} timed out after 60 s and was killed"}
    shapes = {"crash": ("wrb", lambda code, a, b: (200, doc(3, None))),
              "timeout": ("wrc", lambda code, a, b: (504, timeout)),
              "dropped": ("wrd", lambda code, a, b: None),
              "list": ("wre", lambda code, a, b: (200, doc(0, ["not", "an", "object"]))),
              "string": ("wrf", lambda code, a, b: (200, doc(0, "true"))),
              "continue-text": ("wrg", lambda code, a, b: (200, doc(0, {**a["output"], "continue": "true"}))),
              "continue-one": ("wrh", lambda code, a, b: (200, doc(0, {**a["output"], "continue": 1}))),
              "exit-one": ("wrq", lambda code, a, b: (200, doc(1, a["output"]))),
              "exit-one-kept": ("wru", lambda code, a, b: (200, doc(1, a["output"], kept=True))),
              "no-status": ("wrr", lambda code, a, b: (200, doc(0, {k: v for k, v in a["output"].items()
                                                                     if k != "status"}))),
              "no-status-kept": ("wrx", lambda code, a, b: (200, doc(0, {k: v for k, v in a["output"].items()
                                                                          if k != "status"}, kept=True)))}
    # The end status that finish_run sends (#418). A build with no output object, or an output with no status, leaves
    # the list of findings incomplete. The three that keep the real output say status ok, and write_report.py reads them
    # as incomplete too, because the build answer did not go on (#431). Each shape ends the run incomplete.
    ends = {label: "incomplete" for label in shapes}
    seen = {}
    for label, (thread, change) in shapes.items():
        rc, st, err, new, _ = night(d, port, thread, change={BUILD: change})
        built = [x for x in new if x["step"] == BUILD]
        found = len(((built[0]["answer"] or {}).get("findings") or []) if built else [])
        writes = [x for x in new if x["step"] == "morning-check-write-report-with-ledger"]
        invs = (writes[0]["body"] or {}).get("investigations") if writes else None
        steps = t.steps_of(new)
        sent = finish_sent(new)
        seen[label] = (rc == 0 and "stopped" not in st and found > 0 and len(writes) == 1 and invs == []
                       and "investigation-step" not in steps and "morning-check-check-input" not in steps
                       and sent == [ends[label]],
                       rc, found, len(writes), steps.count("investigation-step"), err[-100:], sent)
    ok = all(v[0] for v in seen.values())
    print(f"FLAG build-stops {'PASS' if ok else 'FAIL'}: " + " ".join(
        f"{k}=({v[0]} rc={v[1]} found={v[2]} writes={v[3]} investigated={v[4]} finish={v[6]}"
        f"{'' if v[0] else ' err=' + repr(v[5])})" for k, v in seen.items()))
    return ok


WRITE, LEDGER = "morning-check-write-report-with-ledger", t.LEDGER
HISTORY = "morning-check-finding-history"
MISSING = object()


def finish_sent(new):
    """The word of each finish_run call that the run sent to the ledger, in order. The interpreter's finish_run body has no
    run_status: it sends the stop and the report, and the real ledger step picks the word from them (pick_run_status), as
    t.ledger_calls does."""
    return [word for call, _, word in t.ledger_calls(new) if call == "finish_run"]


def with_complete(value, **more):
    """The report write's real answer with findings_complete `value` in its output (dropped for MISSING), and `more`."""
    def change(code, a, b):
        o = {k: v for k, v in a["output"].items() if k != "findings_complete"}
        return code, doc(0, {**o, **more} if value is MISSING else {**o, **more, "findings_complete": value})
    return change


def finish_status(d, port):
    """#418: finish_run sends succeeded only when the report write's output says findings_complete the boolean true, as
    n8n's `output?.findings_complete === true`; false, a missing field, null, "true" and 1 send incomplete. A pick-up
    whose write answers already_done with findings_complete false sends incomplete. A write that did not go on sends
    failed only, with findings_complete false or true (a failed write on a complete night), as n8n's "Report written?"
    goes to "Finish run, failed" before "Finish run" reads findings_complete. A history that failed (#494) sends incomplete
    on a night whose findings are complete."""
    seen = {}
    for label, thread, change, end in (("clean", "wfa", None, "succeeded"),
                                       ("true", "wfb", with_complete(True), "succeeded"),
                                       ("false", "wfc", with_complete(False), "incomplete"),
                                       ("missing", "wfd", with_complete(MISSING), "incomplete"),
                                       ("null", "wfe", with_complete(None), "incomplete"),
                                       ("text-true", "wff", with_complete("true"), "incomplete"),
                                       ("one", "wfg", with_complete(1), "incomplete")):
        rc, st, err, new, _ = night(d, port, thread, change={WRITE: change} if change else None)
        sent = finish_sent(new)
        seen[label] = (rc == 0 and "stopped" not in st and sent == [end], rc, sent)
    rc0, st0, err0, new0, _ = night(d, port, "wfh", drops={WRITE: 3})
    done = with_complete(False, written=False, already_written=True, differs=False,
                         ledger={"decision": "already_done", "attempts": 1, "holder_run_key": "wfh"})
    rc, st, err, new, _ = night(d, port, "wfh", change={WRITE: done})
    seen["already-done-retry"] = (rc0 == 1 and finish_sent(new0) == ["failed"] and rc == 0 and "stopped" not in st
                                  and t.steps_of(new).count(WRITE) == 1 and finish_sent(new) == ["incomplete"],
                                  rc0, finish_sent(new0), rc, finish_sent(new))
    # #494 item 5: a night whose findings are complete but whose finding history did not leave a history ends incomplete, because
    # the answer's findings_complete is the word of the night. A history that stored (the clean row above) ends succeeded.
    failed_history = {HISTORY: lambda code, a, b: (200, doc(1, {"status": "precondition", "continue": False,
                                                               "messages": ["the stored history does not parse"]}))}
    rc, st, err, new, _ = night(d, port, "wfk", change=failed_history)
    writes = [x for x in new if x["step"] == WRITE]
    # The stand-in of the write answers from the history that it got, so a history of precondition at the write ends the night as incomplete.
    sent = (((writes[0]["body"] or {}).get("history") or {}).get("output") or {}).get("status") if writes else None
    seen["history-failed"] = (rc == 0 and "stopped" not in st and sent == "precondition" and finish_sent(new) == ["incomplete"],
                              rc, sent, finish_sent(new))
    for label, thread, complete in (("not-written", "wfi", False), ("not-written-complete", "wfj", True)):
        stop = with_complete(complete, status="error", **{"continue": False})
        rc, st, err, new, _ = night(d, port, thread, change={WRITE: stop})
        # The interpreter ends at its `stopped` node ("Stopped at write: ..."), and the finish_run it sent before carries the
        # stop of the write, so the real ledger step picks failed whatever findings_complete says.
        snap = c.command(d, port, "state", "--thread", thread)[1]
        seen[label] = (rc == 1 and "Stopped at write:" in st.get("stopped", "") and snap.get("next") == ["stopped"]
                       and finish_sent(new) == ["failed"], rc, finish_sent(new))
    # #278: when finish_run is refused too, the line is "Run not finished: ..." and names the earlier stop after ". Stopped at write: "
    # (the stop, then the write's own line), so a shared cause that fails both does not hide the stop.
    def refuse_finish(code, a, b):
        if (b or {}).get("call") != "finish_run":
            return code, a
        return 200, doc(0, {"status": "error", "continue": False, "messages": ["test ledger refusal 6602"]})
    stop = with_complete(False, status="error", messages=["test write refusal 3391"], **{"continue": False})
    rc, st, err, new, _ = night(d, port, "wfl", change={WRITE: stop, LEDGER: refuse_finish})
    line = st.get("stopped", "")
    head, _, tail = line.partition(". Stopped at write: ")
    seen["not-written-finish-refused"] = (rc == 1 and head.startswith("Run not finished: ") and "test ledger refusal 6602" in head
                                          and tail.startswith('{"step": "write", "status": "error"')
                                          and tail.endswith(": test write refusal 3391"), rc, line[-200:])
    ok = all(v[0] for v in seen.values())
    print(f"FLAG finish-status {'PASS' if ok else 'FAIL'}: " + " ".join(f"{k}={v}" for k, v in seen.items()))
    return ok


def decide_verified(d, port):
    """Plant (a) of #314: decide gets the claims that check-resume verified, not the approval file's."""
    rc, st, err = c.command(d, port, "run", "--thread", "wri")
    path = t.approve(d, "wri")
    a = json.loads(path.read_text(encoding="utf-8"))
    a["jwt_payload"] = {**a["jwt_payload"], "jti": "test-jti-not-verified"}
    path.write_text(json.dumps(a), encoding="utf-8")
    n = len(t.calls(d))
    rc2, st2, err2 = c.command(d, port, "resume", "--thread", "wri", "--approval", str(path))
    decided = [x for x in t.calls(d)[n:] if x["step"] == "morning-check-approval-decide"]
    jti = (((decided[0]["body"] or {}).get("jwt_payload") or {}).get("jti")) if decided else None
    ok = rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0 and jti == "test-jti-wri"
    print(f"FLAG decide-gets-verified-claims {'PASS' if ok else 'FAIL'}: rc={rc} rc2={rc2} decided={len(decided)} "
          f"jti={jti!r} st2={json.dumps(st2)[:100]!r} err={err2[-120:]!r}")
    return ok


def dropped_check(d, port):
    """Plant (b) of #314: a dropped check-resume call is not a verified answer."""
    rc, st, err = c.command(d, port, "run", "--thread", "wrj")
    path = t.approve(d, "wrj")
    p = t.DropProxy(port)
    p.drops = {"approval-check-resume": 1}
    n = len(t.calls(d))
    rc2, st2, err2 = c.command(d, p.port, "resume", "--thread", "wrj", "--approval", str(path))
    kept = t.steps_of(t.calls(d)[n:])
    n2 = len(t.calls(d))
    rc3, st3, err3 = c.command(d, port, "resume", "--thread", "wrj", "--approval", str(path))
    ended = t.steps_of(t.calls(d)[n2:])
    ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and p.seen.get("approval-check-resume") == 1
          and rc2 == 0 and st2.get("next") == ["wait_for_approval"] and kept == []
          and rc3 == 0 and "morning-check-approval-decide" in ended)
    print(f"FLAG dropped-check-resume-keeps-wait {'PASS' if ok else 'FAIL'}: rc2={rc2} next2={st2.get('next')} "
          f"after_drop={kept} rc3={rc3} after_answer={ended} err={err2[-120:]!r}")
    return ok


class TokenLite(c.LiteServer):
    """The test Lite of test_checkpoints.py, which also counts the calls that carried the test token."""

    def do_POST(self):
        if self.headers.get("Authorization") == "Bearer " + TOKEN:
            self.server.bearer += 1
        super().do_POST()


def lite_token(d, port):
    """Plant (c) of #314: the Lite token goes to Lite only, and into no file the run writes."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TokenLite)
    srv.answers, srv.calls, srv.bearer = t.lite_replay(OURS["wrk"]), d / "calls.jsonl", 0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["LITE_MCP_TOKEN"] = TOKEN
    try:
        rc, st, err = c.command(d, port, "run", "--thread", "wrk", lite_url=f"http://127.0.0.1:{srv.server_address[1]}/")
    finally:
        os.environ.pop("LITE_MCP_TOKEN", None)
        srv.shutdown()
    held = []
    for folder, _, files in os.walk(d):
        for name in files:
            p = Path(folder) / name
            try:
                if TOKEN.encode("ascii") in p.read_bytes():
                    held.append(str(p.relative_to(d)))
            except OSError:
                pass
    ok = rc == 0 and st.get("next") == ["wait_for_approval"] and srv.bearer > 0 and held == []
    print(f"FLAG lite-token-in-no-file {'PASS' if ok else 'FAIL'}: rc={rc} bearer_calls={srv.bearer} files={held[:4]} "
          f"err={err[-120:]!r}")
    return ok


def history_order(d, port):
    """Plant (d) of #314: the order of the steps after the investigations, as n8n's."""
    order = ["morning-check-variants-input", "morning-check-build-approvals", "morning-check-finding-history",
             "morning-check-write-report-with-ledger"]
    n = len(t.calls(d))
    rc, st, err = c.command(d, port, "run", "--thread", "wrl")
    got = [s for s in t.steps_of(t.calls(d)[n:]) if s in order]
    ok = rc == 0 and got == order
    print(f"FLAG history-after-approvals {'PASS' if ok else 'FAIL'}: rc={rc} order={got} err={err[-120:]!r}")
    return ok


def no_number_check(d, port):
    """Plant (e) of #314: number-check runs only when check-input answers continue true."""
    stop = lambda code, a, b: (200, doc(1, {**a["output"], "status": "precondition", "continue": False}))  # noqa: E731
    rc, st, err, new, _ = night(d, port, "wrm", change={"morning-check-check-input": stop})
    steps = t.steps_of(new)
    ok = rc == 0 and steps.count("morning-check-check-input") > 0 and "number-check" not in steps
    print(f"FLAG no-number-check-on-stop {'PASS' if ok else 'FAIL'}: rc={rc} check_input={steps.count('morning-check-check-input')} "
          f"number_check={steps.count('number-check')} err={err[-120:]!r}")
    return ok


def variants_error_input(d, port):
    """Addition 1 of #314: the blocking investigations crash, the CPU regression still has a variants input."""
    crash = lambda code, a, b: ((200, doc(3, None)) if str(((b or {}).get("finding") or {}).get("id")).startswith(  # noqa: E731
        "blocking") else (code, a))
    rc, st, err, new, _ = night(d, port, "wrn", change={"investigation-step": crash})
    vi = [x for x in new if x["step"] == "morning-check-variants-input"]
    out = (vi[0]["answer"] or {}) if vi else {}
    inputs = out.get("variants_inputs") or []
    shape = out.get("status") == "error" and out.get("continue") is True and bool(inputs)
    asked = t.steps_of(new).count("query-variants-check")
    ba = [x for x in new if x["step"] == "morning-check-build-approvals"]
    appr = (ba[0]["answer"] or {}) if ba else {}
    waits = (appr.get("status") == "error" and appr.get("continue") is True and len(appr.get("requests") or []) == 1
             and st.get("next") == ["wait_for_approval"])
    ok = rc == 0 and shape and asked == len(inputs) and waits
    print(f"FLAG variants-error-input {'PASS' if ok else 'FAIL'}: rc={rc} shape={shape} output=({out.get('status')}, "
          f"{out.get('continue')}) inputs={len(inputs)} query_variants_checked={asked} approvals=({appr.get('status')}, "
          f"{appr.get('continue')}, {len(appr.get('requests') or [])}) next={st.get('next')} err={err[-120:]!r}")
    return ok


def error_goes_on(code, a, b):
    """The step's real output, when it says continue true, as `error` with continue true at exit 0: the runner keeps it
    whole and answers continue false at the top."""
    o = a.get("output") if isinstance(a, dict) else None
    return (200, doc(0, {**o, "status": "error"})) if isinstance(o, dict) and o.get("continue") is True else (code, a)


def error_goes_on_call(call, hits):
    """error_goes_on for the ledger call `call` only (every call when None); each answer it changes is added to hits."""
    def change(code, a, b):
        if call is not None and (b or {}).get("call") != call:
            return code, a
        new = error_goes_on(code, a, b)
        if new[1] is not a:
            hits.append(1)
        return new
    return change


def number_check_error_input(d, port):
    """The number-check guard reads goes_on, as n8n's "Number check possible?" reads output.continue."""
    rc, st, err, new, _ = night(d, port, "wrv", change={"morning-check-check-input": error_goes_on})
    chk = [x for x in new if x["step"] == "morning-check-check-input"]
    went = [x for x in chk if (x["answer"] or {}).get("continue") is True]
    nums = t.steps_of(new).count("number-check")
    ok = rc == 0 and bool(went) and nums == len(went)
    print(f"FLAG number-check-on-error-input {'PASS' if ok else 'FAIL'}: rc={rc} check_input={len(chk)} "
          f"continue_true={len(went)} number_check={nums} err={err[-120:]!r}")
    return ok


def fix_tests_error_decide(d, port):
    """The fix tests read goes_on, as n8n's "Any approved?" reads output.continue."""
    rc, st, err = c.command(d, port, "run", "--thread", "wrw")
    path = t.approve(d, "wrw")
    p = proxy(port, {"morning-check-approval-decide": error_goes_on})
    n = len(t.calls(d))
    try:
        rc2, st2, err2 = c.command(d, p.server_address[1], "resume", "--thread", "wrw", "--approval", str(path))
    finally:
        p.shutdown()
    new = t.calls(d)[n:]
    decided = [x for x in new if x["step"] == "morning-check-approval-decide"]
    out = (decided[0]["answer"] or {}) if decided else {}
    approved = out.get("approved") or [] if out.get("continue") is True else []
    tests = t.steps_of(new).count("fix-test")
    ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0
          and p.seen.get("morning-check-approval-decide") == 1 and bool(approved) and tests == len(approved))
    print(f"FLAG fix-tests-on-error-decide {'PASS' if ok else 'FAIL'}: rc={rc} rc2={rc2} decided={len(decided)} "
          f"approved={len(approved)} fix_tests={tests} st2={json.dumps(st2)[:100]!r} err={err2[-120:]!r}")
    return ok


def stop_decide(code, a, b):
    """decide's real output with continue false, its approved list kept: n8n's "Any approved?" stops."""
    o = a.get("output") if isinstance(a, dict) else None
    return (200, doc(0, {**o, "continue": False})) if isinstance(o, dict) and o.get("approved") else (code, a)


def fix_tests_stop_decide(d, port):
    """The fix tests read decide's own answer: continue false with the approved list kept runs no fix-test."""
    rc, st, err = c.command(d, port, "run", "--thread", "wse")
    path = t.approve(d, "wse")
    p = proxy(port, {"morning-check-approval-decide": stop_decide})
    n = len(t.calls(d))
    try:
        rc2, st2, err2 = c.command(d, p.server_address[1], "resume", "--thread", "wse", "--approval", str(path))
    finally:
        p.shutdown()
    new = t.calls(d)[n:]
    decided = [x for x in new if x["step"] == "morning-check-approval-decide"]
    approved = ((decided[0]["answer"] or {}) if decided else {}).get("approved") or []
    tests = t.steps_of(new).count("fix-test")
    ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0
          and p.seen.get("morning-check-approval-decide") == 1 and bool(approved) and tests == 0)
    print(f"FLAG fix-tests-stop-on-decide {'PASS' if ok else 'FAIL'}: rc={rc} rc2={rc2} decided={len(decided)} "
          f"approved={len(approved)} fix_tests={tests} st2={json.dumps(st2)[:100]!r} err={err2[-120:]!r}")
    return ok


def kept_exit_one(code, a, b):
    """The step's real output, when it says continue true, kept whole at exit code 1: goes_on stops it."""
    o = a.get("output") if isinstance(a, dict) else None
    return (200, doc(1, o, kept=True)) if isinstance(o, dict) and o.get("continue") is True else (code, a)


def number_check_exit_one(d, port):
    """The number-check guard reads goes_on: check-input's output of continue true kept at exit 1 runs no number-check."""
    rc, st, err, new, _ = night(d, port, "wsf", change={"morning-check-check-input": kept_exit_one})
    chk = [x for x in new if x["step"] == "morning-check-check-input"]
    kept = [x for x in chk if (x["answer"] or {}).get("continue") is True]
    nums = t.steps_of(new).count("number-check")
    ok = rc == 0 and bool(kept) and nums == 0
    print(f"FLAG number-check-exit-one-kept {'PASS' if ok else 'FAIL'}: rc={rc} check_input={len(chk)} "
          f"kept={len(kept)} number_check={nums} err={err[-120:]!r}")
    return ok


def approvals_stops(d, port):
    """The approvals branch reads goes_on too: the real answer with exit code 1, and an output that is not an object, do
    not wait for approval."""
    seen = {}
    for label, thread, change in (("exit-one", "wrs", lambda code, a, b: (200, doc(1, a["output"]))),
                                  ("list", "wrt", lambda code, a, b: (200, doc(0, ["not", "an", "object"])))):
        rc, st, err, new, _ = night(d, port, thread, change={"morning-check-build-approvals": change})
        built = [x for x in new if x["step"] == "morning-check-build-approvals"]
        asked = ((built[0]["answer"] or {}).get("continue") is True) if built else False
        seen[label] = (rc == 0 and st.get("next") == [] and asked, rc, st.get("next"), asked, err[-100:])
    ok = all(v[0] for v in seen.values())
    print(f"FLAG approvals-stops {'PASS' if ok else 'FAIL'}: " + " ".join(f"{k}={v}" for k, v in seen.items()))
    return ok


def server_list_failed(d, port):
    """Addition 2 of #314: a failed or empty list_servers is the stand-in '(server list)', and the build step keeps Lite's
    message, as n8n and Windmill."""
    seen = {}
    for thread, listed, said in (("wro", {"status": "error", "message": "test refusal 4417"}, "test refusal 4417"),
                                 ("wrp", {"servers": []}, "Lite listed no servers")):
        (d / f"lite-{thread}.json").write_text(json.dumps({**t.lite_replay(OURS[thread]), "list_servers": listed}),
                                               encoding="utf-8")
        rc, st, err, new, _ = night(d, port, thread)
        built = [x for x in new if x["step"] == BUILD]
        out = (built[0]["answer"] or {}) if built else {}
        cannot = out.get("could_not_check") or []
        seen[thread] = (rc == 0 and out.get("status") == "error" and out.get("continue") is False and bool(cannot)
                        and all(x.get("server") == "(server list)" for x in cannot) and said in json.dumps(out),
                        rc, out.get("status"), json.dumps(out.get("messages"))[:120])
    ok = all(v[0] for v in seen.values())
    print(f"FLAG server-list-failed {'PASS' if ok else 'FAIL'}: " + " ".join(f"{k}={v}" for k, v in seen.items()))
    return ok


def stops_read_output(d, port):
    """The six stops that end the run read goes_on, as n8n's Ifs read output.continue."""
    ledger, write = LEDGER, WRITE
    seen = {}
    for label, thread, name, call in (("run-window", "wry", "morning-check-run-window", None),
                                      ("ledger-start", "wrz", ledger, "start_run"), ("report-write", "wsa", write, None),
                                      ("finish-run", "wsb", ledger, "finish_run")):
        hits = []
        rc, st, err, new, _ = night(d, port, thread, change={name: error_goes_on_call(call, hits)})
        seen[label] = (rc == 0 and "stopped" not in st and len(hits) == 1, rc, len(hits), err[-100:])
    # The ledger restart of a pick-up at write_report: three dropped writes stop the run, and the rerun starts it again.
    rc0, st0, err0, _, _ = night(d, port, "wsc", drops={write: 3})
    hits = []
    rc, st, err, new, _ = night(d, port, "wsc", change={ledger: error_goes_on_call("start_run", hits)})
    seen["ledger-restart"] = (rc0 == 1 and rc == 0 and "stopped" not in st and len(hits) == 1
                              and t.steps_of(new).count(write) == 1, rc0, rc, len(hits), err[-100:])
    # The fixes write after a verified answer.
    rc, st, err = c.command(d, port, "run", "--thread", "wsd")
    path = t.approve(d, "wsd")
    hits = []
    p = proxy(port, {"morning-check-write-report": error_goes_on_call(None, hits)})
    try:
        rc2, st2, err2 = c.command(d, p.server_address[1], "resume", "--thread", "wsd", "--approval", str(path))
    finally:
        p.shutdown()
    seen["fixes-write"] = (rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0 and "stopped" not in st2
                           and st2.get("next") == [] and len(hits) == 1, rc, rc2, len(hits), err2[-100:])
    ok = all(v[0] for v in seen.values())
    print(f"FLAG stops-read-output {'PASS' if ok else 'FAIL'}: " + " ".join(f"{k}={v}" for k, v in seen.items()))
    return ok


def continue_text_call(call, hits, value):
    """The step's real output, when it says continue true, with continue `value` ("true" or 1) at exit 0, for the
    ledger call `call` only (every call when None): the runner keeps the output (its continue is not the boolean true)
    and answers error with continue false at the top. Each answer it changes is added to hits."""
    def change(code, a, b):
        if call is not None and (b or {}).get("call") != call:
            return code, a
        o = a.get("output") if isinstance(a, dict) else None
        if not (isinstance(o, dict) and o.get("continue") is True):
            return code, a
        hits.append(1)
        return 200, doc(0, {**o, "continue": value})
    return change


def stops_on(d, port, v, threads):
    """The six stops, each on its own night of `threads`, with the step's continue `v` in place of true."""
    ledger, write = LEDGER, WRITE
    seen = {}
    for label, thread, name, call, text in (("run-window", threads[0], "morning-check-run-window", None, "Stopped at window:"),
                                            ("ledger-start", threads[1], ledger, "start_run", "Ledger start failed"),
                                            ("report-write", threads[2], write, None, "Stopped at write:"),
                                            ("finish-run", threads[3], ledger, "finish_run", "Run not finished: ")):
        hits = []
        rc, st, err, new, _ = night(d, port, thread, change={name: continue_text_call(call, hits, v)})
        # The word that the real ledger step picks from each finish_run body (t.ledger_calls); the stop of the report write sends
        # failed once, and the finish_run that did not go on is the one call whose answer the test changed.
        failed = [w for w in finish_sent(new) if w == "failed"]
        # The line of a finish_run that did not go on is the whole "Run not finished: ..." line, and it names no earlier stop
        # on a night that had none.
        line = st.get("stopped", "")
        pinned = line.startswith(text) and ". Stopped at " not in line if label == "finish-run" else text in line
        seen[label] = (rc == 1 and pinned and len(hits) == 1
                       and len(failed) == (1 if label == "report-write" else 0), rc, len(hits), len(failed))
    rc0, st0, err0, _, _ = night(d, port, threads[4], drops={write: 3})
    hits = []
    rc, st, err, new, _ = night(d, port, threads[4], change={ledger: continue_text_call("start_run", hits, v)})
    seen["ledger-restart"] = (rc0 == 1 and rc == 1 and "Ledger restart failed" in st.get("stopped", "") and len(hits) == 1
                              and write not in t.steps_of(new), rc0, rc, len(hits))
    rc, st, err = c.command(d, port, "run", "--thread", threads[5])
    path = t.approve(d, threads[5])
    hits = []
    p = proxy(port, {"morning-check-write-report": continue_text_call(None, hits, v)})
    try:
        rc2, st2, err2 = c.command(d, p.server_address[1], "resume", "--thread", threads[5], "--approval", str(path))
    finally:
        p.shutdown()
    seen["fixes-write"] = (rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 1
                           and "Stopped at fixes:" in st2.get("stopped", "") and len(hits) == 1, rc, rc2, len(hits))
    return seen


def stops_read_continue_true(d, port):
    """The six stops go on only for continue the boolean true, as n8n's `$json.output?.continue === true`: the text
    "true" stops a truthy read, and 1 stops a truthy read and a read of `== True`."""
    seen = {f"{k}-{v}": x for v, threads in (("true", ("wsg", "wsh", "wsi", "wsj", "wsk", "wsl")),
                                             (1, ("wsm", "wsn", "wso", "wsp", "wsq", "wsr")))
            for k, x in stops_on(d, port, v, threads).items()}
    ok = all(x[0] for x in seen.values())
    print(f"FLAG stops-read-continue-true {'PASS' if ok else 'FAIL'}: " + " ".join(f"{k}={x}" for k, x in seen.items()))
    return ok


def answer_cannot_end_the_wait(d, port):
    """#576: the flag that the wait ran out is the engine's own read of wait_until (or the listener's wake), never a field of an
    answer. A refused answer long before wait_until whose file says wait_ran_out and ran_out keeps the wait, and decide does not
    run. The signed answer of the same night then ends it, and decide gets wait_ran_out false."""
    rc, st, err = c.command(d, port, "run", "--thread", "wfk")
    path = t.approve(d, "wfk", name="wfk-unsigned", signed=False)
    a = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**a, "wait_ran_out": True, "ran_out": True}), encoding="utf-8")
    n = len(t.calls(d))
    rc2, st2, err2 = c.command(d, port, "resume", "--thread", "wfk", "--approval", str(path))
    kept = t.steps_of(t.calls(d)[n:])
    signed = t.approve(d, "wfk")
    a = json.loads(signed.read_text(encoding="utf-8"))
    signed.write_text(json.dumps({**a, "wait_ran_out": True, "ran_out": True}), encoding="utf-8")
    n2 = len(t.calls(d))
    rc3, st3, err3 = c.command(d, port, "resume", "--thread", "wfk", "--approval", str(signed))
    decided = [x for x in t.calls(d)[n2:] if x["step"] == "morning-check-approval-decide"]
    flag = (decided[0]["body"] or {}).get("wait_ran_out", "absent") if decided else "no decide"
    ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0 and st2.get("next") == ["wait_for_approval"]
          and kept == ["approval-check-resume"] and rc3 == 0 and flag is False)
    print(f"FLAG answer-cannot-end-the-wait {'PASS' if ok else 'FAIL'}: next2={st2.get('next')} after_refused={kept} "
          f"decide_flag={flag!r} rc3={rc3} err={(err2 or err3)[-120:]!r}")
    return ok


CASES = {"gate-error-finding": gate_error_finding, "build-stops": build_stops,
         "variants-error-input": variants_error_input, "approvals-stops": approvals_stops,
         "server-list-failed": server_list_failed,
         "decide-gets-verified-claims": decide_verified, "dropped-check-resume-keeps-wait": dropped_check,
         "lite-token-in-no-file": lite_token, "history-after-approvals": history_order,
         "no-number-check-on-stop": no_number_check, "number-check-on-error-input": number_check_error_input,
         "fix-tests-on-error-decide": fix_tests_error_decide, "stops-read-output": stops_read_output,
         "fix-tests-stop-on-decide": fix_tests_stop_decide, "number-check-exit-one-kept": number_check_exit_one,
         "stops-read-continue-true": stops_read_continue_true, "finish-status": finish_status,
         "answer-cannot-end-the-wait": answer_cannot_end_the_wait}


def main():
    d = lab_folder("lg-wiring-")
    runner, port = c.start(d)
    if runner is None:
        print("FLAG setup FAIL: the runner did not answer /health")
        return 1
    results = {}
    try:
        for name, case in CASES.items():
            results[name] = case(d, port)
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == 18 else 1


MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. A run that fails (a result that is not 0, or an
    exception) keeps them and prints their paths, so the failure can be read."""
    code = 1
    try:
        code = run(*args)
        return code
    finally:
        keep = bool(code) and keep_failed
        for made in MADE_FOLDERS:
            if keep:
                print(f"FLAG kept the folder of the failed run: {made}", file=sys.stderr)
            else:
                shutil.rmtree(made, ignore_errors=True)
        MADE_FOLDERS.clear()


if __name__ == "__main__":
    sys.exit(run_and_clean(main))
