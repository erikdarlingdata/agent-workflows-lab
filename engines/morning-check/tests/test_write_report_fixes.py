"""Test of the section "Fixes waiting for approval" and the `fixes` mode of write_report.py, with a planted defect for each rule.

    python engines/morning-check/tests/test_write_report_fixes.py

Each case builds its own report folder, runs the step, and returns the list of what it found wrong (empty when it passes).
A case names the planted defects that it must catch, and the tests run each case once as it is, and once with each of its
defects planted.
"""
import atexit
import contextlib
import copy
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
sys.path.insert(0, str(cb.MC.parents[1] / "components" / "approval-gate"))
import approval_decide  # noqa: E402
import approval_gate  # noqa: E402
import mc_common  # noqa: E402
import write_report  # noqa: E402

# The fixes mode reads the result folder of the fix test settings file (#153). The cases use their own settings file, so the file of whoever runs
# the tests is never read and a result folder that is not there is the default.
SCRATCH = tempfile.TemporaryDirectory(prefix="write-report-fixes-")
atexit.register(SCRATCH.cleanup)


def config_for(results_dir):
    """The config of the engine with a fix test settings file in SCRATCH that names `results_dir`."""
    named = Path(SCRATCH.name) / f"settings-{abs(hash(str(results_dir)))}.json"
    named.write_text(json.dumps({"result_dir": str(results_dir)}), encoding="utf-8")
    config = copy.deepcopy(mc_common.load_config())
    config["fix_test"]["settings_file"] = str(named)
    return config


CONFIG = config_for(Path(SCRATCH.name) / "no-results")
FULL = cb.load(cb.MC / "cases" / "write_report" / "report-shows-every-part-and-never-calls-a-stop-clean.json")["input"]
KEY = FULL["run_key"]
URL = "http://127.0.0.1:5678/webhook-waiting/1"
SIGNER = cb.MC.parents[1] / "components" / "approval-gate" / "sign_approval.py"
HEAD = "## Fixes waiting for approval"
INTRO = ("Each request below is answered with the signer. The signer needs `--approver` with the name of the owner of your key, "
         "and it shows the same text again before it asks.")
O = {name: getattr(write_report, name) for name in ("approvals_of", "read_approval_file", "render_approvals", "render_fixes", "entry_of",
                                                    "fix_test_of", "sign_command_of", "write_pair", "decisions_by_id", "fix_tests_by_id", "analyse_fixes", "fixes_paths", "stored_results", "stored_result_of",
                                                    "result_folder_of", "outcomes_of_disk", "verdict", "run", "resume_refused_of", "clean_reasons")}


def request(finding_id, sql="SELECT 1 AS x;", run_key=KEY):
    action = {"kind": "compare_query_variants", "target": "test-instance/CopyDb",
              "payload": {"finding_id": finding_id, "source": {"server": "test-server-1", "database": "Source", "query_id": 7},
                          "copy": {"server": "test-instance", "database": "CopyDb"}, "runs": 3, "result_columns": None,
                          "variants": [{"variant_id": 1, "variant_name": "original", "variant_sql": "SELECT 1;"},
                                       {"variant_id": 2, "variant_name": "rewrite", "variant_sql": sql}]}}
    made = approval_gate.request({"action": action, "run_key": run_key, "resume_url": URL, "approvers": ["tester"],
                                  "expires_in_minutes": 120, "now": "2026-01-15T06:30:00Z"})
    return {"request_id": made["request"]["request_id"], "payload_hash": made["request"]["payload_hash"],
            "action": made["request"]["action"], "shows": made["shows"]}, made["request"]["expires_at"]


def approval_doc(requests, run_key=KEY):
    return {"run_key": run_key, "resume_url": URL, "expires_at": requests[0][1], "requests": [r for r, _ in requests]}


def sign_line(folder, key=KEY):
    """The line the approver copies, built here from the two paths and not by the step: the signer, the approval file in the folder, and the
    placeholder for the name of the approver."""
    return f'python "{SIGNER.as_posix()}" "{(Path(folder) / (key + ".approval.json")).as_posix()}" --approver "<name>"'


def shown(r, expires_at, finding_id, sign):
    return [f"### Request `{r['request_id']}`: `{finding_id}`", "", f"Deadline `{expires_at}`.", "", "```", *r["shows"].splitlines(), "```",
            "", "To answer it, run:", "", "```", sign, "```", ""]


def report(approvals, files=None, build_files=None):
    """(the answer, the Markdown, the JSON, the folder listing) of a report with `approvals`, and `files` {name: text} put in the folder."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in (files or {}).items():
            (Path(tmp) / name).write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")
        doc = copy.deepcopy(FULL)
        if approvals is not None:
            doc["approvals"] = approvals
        out = write_report.run(doc, CONFIG, report_dir=tmp)
        md = Path(out["md_path"]).read_text(encoding="utf-8")
        return out, md, json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))


def section(md):
    lines = md.split("\n")
    out = []
    for line in lines[lines.index(HEAD) + 1:]:
        if line.startswith("## "):
            break
        out.append(line)
    return out


def expect(problems, label, got, want):
    if got != want:
        problems.append(f"{label}: got {got!r}, wanted {want!r}")


CASES = []


def case(name, *plants):
    def register(fn):
        CASES.append((name, plants, fn))
        return fn
    return register


# ---------------------------------------------------------------------------------------------------------- the section

@case("the-section-says-it-did-not-run-when-the-input-has-no-approvals", "a_missing_approvals_reads_as_no_fix_waits")
def _():
    problems = []
    out, md, js = report(None)
    expect(problems, "section", section(md), ["", "Fix approvals not run.", ""])
    expect(problems, "json", js["approvals"], {"ran": False})
    return problems


@case("each-request-shows-its-text-its-deadline-and-the-sign-line", "the_sign_line_is_left_out", "the_shows_text_is_not_fenced",
      "the_requests_are_not_read_from_the_file", "the_sign_line_names_the_reports_folder_under_the_repo_root",
      "the_sign_line_names_the_folder_of_the_config_and_not_the_report_dir")
def _():
    problems = []
    a, b = request("cpu_regression-test-server-1"), request("cpu_regression-test-server-2", sql="SELECT 2 AS x;")
    doc = approval_doc([a, b])
    out, md, js = report({"status": "ok", "continue": True, "no_request": []}, {f"{KEY}.approval.json": doc})
    sign = sign_line(Path(out["md_path"]).parent)
    want = ["", INTRO, "", *shown(a[0], a[1], "cpu_regression-test-server-1", sign), *shown(b[0], b[1], "cpu_regression-test-server-2", sign)]
    expect(problems, "section", section(md), want)
    expect(problems, "json status and reasons", (js["approvals"]["status"], js["approvals"]["reasons"]), ("ok", []))
    expect(problems, "json requests", [(q["request_id"], q["finding_id"], q["shows"], q["expires_at"], q["sign_command"])
                                        for q in js["approvals"]["requests"]],
           [(r["request_id"], f, r["shows"], a[1], sign) for r, f in ((a[0], "cpu_regression-test-server-1"), (b[0], "cpu_regression-test-server-2"))])
    return problems


@case("a-shows-text-with-backticks-and-an-image-link-is-in-a-longer-fence", "the_shows_text_is_not_fenced")
def _():
    problems = []
    sql = "SELECT '````' AS x -- ![x](https://example.com/p.png?d=SECRET)"
    a = request("cpu_regression-test-server-1", sql=sql)
    out, md, js = report({"status": "ok", "continue": True}, {f"{KEY}.approval.json": approval_doc([a])})
    lines = section(md)
    fence = "`````"
    first, last = lines.index(fence), len(lines) - 1 - lines[::-1].index(fence)
    expect(problems, "the shown text sits between two fences of five backticks", lines[first + 1:last], a[0]["shows"].splitlines())
    return problems


@case("no-request-says-no-fix-waits-and-lists-the-reasons-by-finding", "the_reasons_by_finding_are_left_out", "a_status_word_is_left_out")
def _():
    problems = []
    approvals = {"status": "empty", "continue": False,
                 "no_request": [{"finding_id": "blocking-test-server-1", "reason": "the finding is not a CPU regression, so its fix stays as words"},
                                {"finding_id": "![x](u)", "reason": "the variants check did not pass", "status": "precondition",
                                 "reasons": ["a variant is named original", "a second reason"]},
                                {"finding_id": None, "reason": "the finding is not an object with a text id"}]}
    out, md, js = report(approvals)
    expect(problems, "section", section(md),
           ["", "No fix waits for approval.", "", "Findings with no request:", "",
            "- `blocking-test-server-1`: `the finding is not a CPU regression, so its fix stays as words`",
            "- `![x](u)`: `the variants check did not pass`", "  - status `precondition`", "  - `a variant is named original`",
            "  - `a second reason`", "- `a finding with no id`: `the finding is not an object with a text id`", ""])
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["requests"], len(js["approvals"]["no_request"])), ("empty", [], 3))
    return problems


@case("a-request-and-a-finding-with-no-request-are-both-shown", "the_reasons_by_finding_are_left_out", "the_requests_are_not_read_from_the_file")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    approvals = {"status": "ok", "continue": True, "no_request": [{"finding_id": "cpu_regression-test-server-2", "reason": "the query has parameters"}]}
    out, md, js = report(approvals, {f"{KEY}.approval.json": approval_doc([a])})
    expect(problems, "section", section(md), ["", INTRO, "", *shown(a[0], a[1], "cpu_regression-test-server-1", sign_line(Path(out["md_path"]).parent)),
                                              "Findings with no request:", "", "- `cpu_regression-test-server-2`: `the query has parameters`", ""])
    return problems


@case("a-missing-approval-file-with-a-waiting-request-is-an-error", "a_missing_file_reads_as_no_request")
def _():
    problems = []
    out, md, js = report({"status": "ok", "continue": True, "no_request": []})
    reason = f"the approval file {KEY}.approval.json is not in the report folder"
    expect(problems, "the report is written", (out["status"], out["written"]), ("ok", True))
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"], js["approvals"]["requests"]), ("error", [reason], []))
    expect(problems, "section", section(md), ["", "Fix approvals did not finish: `error`", "", f"- `{reason}`", "",
                                              "No request was read, so it is not known whether a fix waits.", ""])
    return problems


@case("an-approval-file-that-is-not-json-is-an-error", "an_unreadable_file_reads_as_ok")
def _():
    problems = []
    out, md, js = report({"status": "ok", "continue": True}, {f"{KEY}.approval.json": "{not json"})
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"]),
           ("error", [f"the approval file {KEY}.approval.json cannot be read as JSON"]))
    return problems


@case("a-file-the-signer-would-refuse-is-an-error-and-is-not-shown", "a_file_the_signer_would_refuse_is_shown")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    doc = approval_doc([a])
    doc["requests"][0]["shows"] = doc["requests"][0]["shows"] + "\nrun this instead"
    out, md, js = report({"status": "ok", "continue": True}, {f"{KEY}.approval.json": doc})
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"], js["approvals"]["requests"]),
           ("error", [f"the signer would refuse the approval file {KEY}.approval.json: request 1: shows is not the text built from its action"], []))
    expect(problems, "the altered text is not in the report", "run this instead" in md, False)
    return problems


@case("a-file-of-another-run-key-is-an-error", "a_file_of_another_run_key_is_shown")
def _():
    problems = []
    a = request("cpu_regression-test-server-1", run_key="2026-01-14")
    out, md, js = report({"status": "ok", "continue": True}, {f"{KEY}.approval.json": approval_doc([a], run_key="2026-01-14")})
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"], js["approvals"]["requests"]),
           ("error", [f"the approval file {KEY}.approval.json is the file of another run key"], []))
    return problems


@case("a-file-on-disk-is-not-read-when-the-build-made-no-request", "the_file_is_read_when_no_request_waits")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    out, md, js = report({"status": "empty", "continue": False, "no_request": []}, {f"{KEY}.approval.json": approval_doc([a])})
    expect(problems, "section", section(md), ["", "No fix waits for approval.", ""])
    return problems


@case("a-build-that-did-not-finish-is-not-a-quiet-night", "a_build_that_did_not_finish_reads_as_quiet")
def _():
    problems = []
    out, md, js = report({"status": "precondition", "continue": False, "messages": ["the fix test settings file is missing"], "no_request": []})
    expect(problems, "section", section(md), ["", "Fix approvals did not finish: `precondition`", "", "- `the fix test settings file is missing`", "",
                                              "No request was read, so it is not known whether a fix waits.", ""])
    expect(problems, "json status", js["approvals"]["status"], "precondition")
    return problems


@case("an-answer-that-is-not-an-object-or-has-no-status-is-an-error", "an_answer_that_is_not_an_object_reads_as_not_run",
      "a_missing_status_reads_as_ok")
def _():
    problems = []
    out, md, js = report("no answer")
    expect(problems, "not an object", (js["approvals"]["ran"], js["approvals"]["status"], js["approvals"]["reasons"]),
           (True, "error", ["the approval step gave no answer"]))
    out, md, js = report({"continue": False, "no_request": []})
    expect(problems, "no status", (js["approvals"]["status"], js["approvals"]["reasons"]), ("error", ["the approval step gave no status"]))
    return problems


@case("a-no-request-list-that-is-not-a-list-of-objects-is-an-error", "a_bad_no_request_reads_as_empty")
def _():
    problems = []
    out, md, js = report({"status": "empty", "continue": False, "no_request": "none"})
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"]),
           ("error", ["no_request of the approval step is not a list of objects"]))
    return problems


@case("a-number-check-with-an-unsupported-that-is-not-a-list-is-a-broken-check", "a_non_list_unsupported_reads_as_an_empty_list")
def _():
    problems = []
    inv = {"continue": True, "result": {}, "tool_data_truncated": False}
    for broken in ("yes", True, 1, {}, 0, False, ""):
        got = write_report.verdict(inv, None, {"status": "ok", "continue": True, "unsupported": broken, "checked": 3})
        expect(problems, f"unsupported {broken!r}", got[:2], ("number check could not run", True))
    for clean in (None, []):
        got = write_report.verdict(inv, None, {"status": "ok", "continue": True, "unsupported": clean, "checked": 3})
        expect(problems, f"unsupported {clean!r}", got[:2], ("numbers supported", False))
    return problems


# ---------------------------------------------------------------------------------------------------- the fixes mode

ROW1 = {"variant_id": 1, "variant_name": "original", "results_match": "original", "result_rows": 50, "missing_rows": None, "extra_rows": None,
        "cpu_ms_avg": 2, "cpu_ms_min": 2, "duration_ms_avg": 1, "duration_ms_min": 1, "duration_vs_original": 1.0, "error_message": None}
ROW2 = dict(ROW1, variant_id=2, variant_name="rewrite", results_match="yes", missing_rows=0, extra_rows=0)


def fix_test_output(rid, **more):
    return {"status": "ok", "continue": True, "already_done": False, "reasons": [], "variants": [ROW1, ROW2], "matching": [2],
            "run_key": KEY, "request_id": rid, **more}


def decision(rid, outcome, reasons=(), approver=None, answered_at=None):
    return {"request_id": rid, "outcome": outcome, "reasons": list(reasons), "approver": approver, "jti": None, "answered_at": answered_at}


def fixes(requests, decisions, fix_tests, files=None, decide=None, stored=None, **more):
    """(the answer, the Markdown or None, the JSON or None) of a fixes write with an approval file of `requests`. `stored` {name: text} puts
    files in the result folder (a text of None makes a folder of that name) of the fix test (an empty dict makes the folder), and with it the settings file names that folder."""
    with tempfile.TemporaryDirectory() as tmp:
        config = CONFIG
        if stored is not None:
            (Path(tmp) / "results").mkdir()
            config = config_for(Path(tmp) / "results")
            for name, text in stored.items():
                if text is None:  # a folder with the name of the file: opening it is an OSError, not a missing file
                    (Path(tmp) / "results" / name).mkdir()
                else:
                    (Path(tmp) / "results" / name).write_text(text, encoding="utf-8")
        if requests is not None:
            (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(requests)), encoding="utf-8")
        for name, text in (files or {}).items():
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": decide or {"status": "ok", "continue": True, "messages": [], "decisions": decisions,
                                                                         "approved": []}, "fix_tests": fix_tests, **more}
        out = write_report.run(doc, config, report_dir=tmp)
        if "md_path" not in out or not Path(out["md_path"]).exists():
            return out, None, None
        return out, Path(out["md_path"]).read_text(encoding="utf-8"), json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))


@case("every-request-gets-one-entry-for-what-became-of-it", "an_approved_request_with_no_result_reads_as_ok",
      "an_unknown_outcome_reads_as_expired", "the_reasons_of_an_invalid_decision_are_left_out", "a_rejected_request_loses_its_approver",
      "the_harness_rows_are_left_out")
def _():
    problems = []
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 8)]
    ids = [r["request_id"] for r, _ in reqs]
    decisions = [decision(ids[0], "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z"),
                 decision(ids[1], "rejected", approver="tester", answered_at="2026-01-15T07:01:00.000000Z"),
                 decision(ids[2], "expired", ["no answer came before 2026-01-15T08:30:00Z"]),
                 decision(ids[3], "invalid", ["the token is not signed for this payload", "the approver is not listed"]),
                 decision(ids[4], "approved", approver="tester", answered_at="2026-01-15T07:02:00.000000Z"),
                 decision(ids[5], "waiting", ["the deadline is not reached"]),
                 decision(ids[6], "maybe")]
    out, md, js = fixes(reqs, decisions, [{"request_id": ids[0], "fix_test": fix_test_output(ids[0])}])
    entries = js["entries"]
    expect(problems, "the answer", (out["status"], out["continue"], out["written"], out["outcomes"]),
           ("ok", True, True, {ids[0]: "approved", ids[1]: "rejected", ids[2]: "expired", ids[3]: "invalid", ids[4]: "approved",
                               ids[5]: "waiting", ids[6]: "unknown"}))
    kept = {"status": "ok", "continue": True, "already_done": False, "reasons": [], "matching": [2], "variants": [ROW1, ROW2]}
    expect(problems, "approved", entries[0], {"request_id": ids[0], "finding_id": "cpu_regression-test-server-1", "outcome": "approved",
                                              "status": "ok", "reasons": [], "approver": "tester", "answered_at": "2026-01-15T07:00:00.000000Z",
                                              "fix_test": kept})
    expect(problems, "rejected", {k: entries[1][k] for k in ("outcome", "status", "approver", "answered_at", "fix_test")},
           {"outcome": "rejected", "status": "ok", "approver": "tester", "answered_at": "2026-01-15T07:01:00.000000Z", "fix_test": None})
    expect(problems, "expired", {k: entries[2][k] for k in ("outcome", "status", "reasons")},
           {"outcome": "expired", "status": "ok", "reasons": ["no answer came before 2026-01-15T08:30:00Z"]})
    expect(problems, "invalid", {k: entries[3][k] for k in ("outcome", "status", "reasons")},
           {"outcome": "invalid", "status": "precondition", "reasons": ["the token is not signed for this payload", "the approver is not listed"]})
    expect(problems, "approved with no result", {k: entries[4][k] for k in ("outcome", "status", "reasons", "fix_test")},
           {"outcome": "approved", "status": "error", "reasons": ["the request was approved and no fix test result was given"],
            "fix_test": {"status": "error", "continue": False, "already_done": False, "reasons": ["the fix test gave no answer"], "matching": [],
                         "variants": []}})
    expect(problems, "waiting", (entries[5]["outcome"], entries[5]["status"]), ("waiting", "ok"))
    expect(problems, "unknown", {k: entries[6][k] for k in ("outcome", "status", "reasons")},
           {"outcome": "unknown", "status": "error", "reasons": ["the approval step gave the outcome 'maybe', which is not known"]})
    lines = md.split("\n")
    expect(problems, "the rejected entry", lines[lines.index(f"### `cpu_regression-test-server-2`: rejected"):][:5],
           ["### `cpu_regression-test-server-2`: rejected", "", f"Request `{ids[1]}`, status `ok`.", "",
            "Answered by `tester` at `2026-01-15T07:01:00.000000Z`."])
    expect(problems, "the harness rows are in a fenced block", "```\n" + ", ".join(f"{k} {v}" for k, v in ROW2.items() if v is not None and k != "variant_id")
           in md or "variant_id 2, variant_name rewrite" in md, True)
    return problems


@case("a-request-with-no-decision-is-an-error-entry-and-the-decide-status-is-kept", "a_request_with_no_decision_reads_as_expired",
      "the_decide_status_is_hidden")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    decide = {"status": "precondition", "continue": False, "messages": ["the fix test settings file is missing"], "decisions": [], "approved": []}
    out, md, js = fixes(reqs, None, [], decide=decide)
    expect(problems, "the entry", {k: js["entries"][0][k] for k in ("outcome", "status", "reasons")},
           {"outcome": "no decision", "status": "error",
            "reasons": ["the approval step gave no decision for this request", "the fix test settings file is missing"]})
    expect(problems, "the decide step", (js["decide_status"], js["decide_messages"]), ("precondition", ["the fix test settings file is missing"]))
    expect(problems, "the Markdown says so", "The approval step did not finish: `precondition`" in md, True)
    return problems


@case("a-wait-that-went-on-after-a-refused-precondition-says-so-under-each-request-and-in-the-json",
      "the_refused_precondition_is_left_out_of_the_record", "the_refused_precondition_line_is_left_out_of_the_md",
      "a_record_always_carries_a_refused_precondition")
def _():
    problems = []
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 3)]
    ids = [r["request_id"] for r, _ in reqs]
    expired = [decision(i, "expired", ["nobody answered before the request expired"]) for i in ids]
    plain = {"status": "ok", "continue": True, "messages": [], "decisions": expired, "approved": []}
    reasons = ["the settings file could not be read", "the approver key is missing"]
    out, md, js = fixes(reqs, None, [], decide=dict(plain, resume_refused_precondition=reasons))
    line = "An answer came back, but the setup could not check it, so it was refused and the wait went on:"
    lines = md.split("\n")
    for n, i in enumerate(ids, 1):
        head = f"### `cpu_regression-test-server-{n}`: expired"
        expect(problems, f"request {n}", lines[lines.index(head):][:9],
               [head, "", line, "", "- `the settings file could not be read`", "- `the approver key is missing`", "", f"Request `{i}`, status `ok`.", ""])
    expect(problems, "the json", js["resume_refused_precondition"], reasons)
    expect(problems, "the line is written once for each request", md.count(line), 2)
    out, md, js = fixes(reqs, None, [], decide=plain)
    expect(problems, "no key in the json without the key", "resume_refused_precondition" in js, False)
    expect(problems, "no line without the key", line in md, False)
    expect(problems, "the request line follows its heading", md.split("\n")[md.split("\n").index("### `cpu_regression-test-server-1`: expired") + 2],
           f"Request `{ids[0]}`, status `ok`.")
    return problems


@case("a-refused-precondition-of-decide-that-is-not-a-list-is-refused", "a_refused_precondition_that_is_not_a_list_is_taken")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    plain = {"status": "ok", "continue": True, "messages": [], "decisions": [decision(rid, "expired")], "approved": []}
    for given in ("text", None, 7, {"a": 1}):
        expect(problems, f"given {given!r}", refused(reqs, None, [], decide=dict(plain, resume_refused_precondition=given)),
               ("precondition", False, ["decide.resume_refused_precondition must be a list"], True))
    return problems


REFUSED_LINE = "An answer came back, but the setup could not check it, so it was refused and the wait went on:"
REFUSED_EMPTY_LINE = "An answer came back, but the setup could not check it, so it was refused and the wait went on."


def refused_reasons(reasons):
    """(the JSON list, the lines of the first request's section from its heading) of a fixes record whose decide gave `reasons` raw."""
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    plain = {"status": "ok", "continue": True, "messages": [], "decisions": [decision(rid, "expired")], "approved": []}
    out, md, js = fixes(reqs, None, [], decide=dict(plain, resume_refused_precondition=reasons))
    lines = md.split("\n")
    return js["resume_refused_precondition"], lines[lines.index("### `cpu_regression-test-server-1`: expired"):]


@case("the-refused-reasons-are-cleaned-cut-and-shown-as-code-spans-and-an-empty-list-gives-the-sentence",
      "the_refused_reasons_are_not_cleaned", "the_refused_reasons_are_not_cut", "the_refused_reasons_are_not_capped",
      "the_refused_line_is_written_for_an_empty_list", "the_refused_line_is_left_out_for_an_empty_list",
      "the_empty_list_sentence_is_written_only_in_the_first_section")
def _():
    problems = []
    got, lines = refused_reasons(["the settings\x07 file", "line one\nline two", "a\u202eb", "x" * 500, 7, "a `tick` here"])
    expect(problems, "the json", got, ["the settings file", "line one line two", "a b", "x" * 300, "7", "a `tick` here"])
    expect(problems, "the bullets are code spans", lines[2:10],
           [REFUSED_LINE, "", "- `the settings file`", "- `line one line two`", "- `a b`", "- `" + "x" * 300 + "`", "- `7`", "- ``a `tick` here``"])
    # 9 reasons and 10 reasons are kept as they are
    for n in (9, 10):
        got, lines = refused_reasons([f"reason {i}" for i in range(1, n + 1)])
        expect(problems, f"{n} reasons in the json", got, [f"reason {i}" for i in range(1, n + 1)])
        expect(problems, f"{n} reasons in the Markdown", [x for x in lines if x.startswith("- ")], [f"- `reason {i}`" for i in range(1, n + 1)])
    # a cut list: 12 reasons give the first 9 and a line that says how many were left out, in the json and under the request
    got, lines = refused_reasons([f"reason {i}" for i in range(1, 13)])
    want = [f"reason {i}" for i in range(1, 10)] + ["and 3 more"]
    expect(problems, "a cut list in the json", got, want)
    expect(problems, "a cut list in the Markdown", [x for x in lines if x.startswith("- ")], [f"- `{x}`" for x in want])
    # a list that decide cut already is not cut again
    got, _ = refused_reasons(want)
    expect(problems, "a list that was cut once", got, want)
    got, lines = refused_reasons([])
    expect(problems, "an empty list in the json", got, [])
    # an empty list is still a refused answer: a full sentence with no colon and no bullets, so the Markdown agrees with the record
    expect(problems, "an empty list gives the sentence", (REFUSED_LINE in lines, lines[:5], [x for x in lines if x.startswith("- ")]),
           (False, ["### `cpu_regression-test-server-1`: expired", "", REFUSED_EMPTY_LINE, "", lines[4]], []))
    expect(problems, "the request line follows the sentence", lines[4].startswith("Request `"), True)
    # #445: the sentence is written in each section, as the colon line is for a list with reasons, so two requests give it twice
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 3)]
    ids = [r["request_id"] for r, _ in reqs]
    plain = {"status": "ok", "continue": True, "messages": [], "decisions": [decision(i, "expired") for i in ids], "approved": []}
    out, md, js = fixes(reqs, None, [], decide=dict(plain, resume_refused_precondition=[]))
    expect(problems, "the sentence is written once for each request", (md.count(REFUSED_EMPTY_LINE), md.count(REFUSED_LINE)), (2, 0))
    lines = md.split("\n")
    for n, i in enumerate(ids, 1):
        head = f"### `cpu_regression-test-server-{n}`: expired"
        expect(problems, f"request {n} with an empty list", lines[lines.index(head):][:5],
               [head, "", REFUSED_EMPTY_LINE, "", f"Request `{i}`, status `ok`."])
    return problems


@case("a-list-of-refused-reasons-that-is-cleaned-twice-is-the-same-list",
      "a_cut_that_ends_on_a_space_keeps_the_space")
def _():
    # #426: decide cleans the list and write_report cleans it again, so a cut that ends on a space must not differ between the two passes
    problems = []
    once = write_report.clean_reasons(["x" * 299 + " y", "ab", "z" * 299 + " " * 5 + "y"])
    expect(problems, "the first pass", once, ["x" * 299, "ab", "z" * 299])
    expect(problems, "the second pass", write_report.clean_reasons(once), once)
    return problems


@case("an-approved-request-takes-the-status-and-reasons-of-its-fix-test", "the_status_of_the_fix_test_is_dropped")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    test = {"status": "precondition", "continue": False, "reasons": ["the login is in db_datawriter"], "request_id": rid}
    out, md, js = fixes(reqs, [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": rid, "fix_test": {"exit_code": 1, "output": test, "stderr_tail": ""}}])
    expect(problems, "the entry", {k: js["entries"][0][k] for k in ("outcome", "status", "reasons", "fix_test")},
           {"outcome": "approved", "status": "precondition", "reasons": [],
            "fix_test": {"status": "precondition", "continue": False, "already_done": False, "reasons": ["the login is in db_datawriter"],
                         "matching": [], "variants": []}})
    return problems


@case("a-fix-test-for-a-request-that-was-not-approved-is-an-error-entry", "a_result_for_an_unapproved_request_is_hidden")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    out, md, js = fixes(reqs, [decision(rid, "rejected", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": rid, "fix_test": fix_test_output(rid)}])
    e = js["entries"][0]
    expect(problems, "the entry", (e["outcome"], e["status"], e["reasons"], e["fix_test"]["status"]),
           ("rejected", "error", ["a fix test result was given for a request that was not approved"], "ok"))
    return problems


NOT_APPROVED_WORDS = "a result that was given for a request that was not approved, so no approved variant ran."
# The rows of the harness as the fixes report writes them for ROW1 and ROW2: one fenced line per variant, each column as `name value`.
HARNESS_ROWS = ["```"] + [", ".join(f"{k} {v[k]}" for k in ROW1) for v in (ROW1, ROW2)] + ["```"]


def fix_test_lines(md, n, outcome):
    """(the lines from the fix test line to the match line, as the section of request `n` holds them) of the Markdown. The section ends at the
    next request heading, so a request whose own lines are missing is not read from the lines of the request after it (#467, field-2 on PR 580)."""
    lines = md.split("\n")
    section = lines[lines.index(f"### `cpu_regression-test-server-{n}`: {outcome}"):]
    section = section[:next((i for i, x in enumerate(section) if i and x.startswith("### ")), len(section))]
    start = next((i for i, x in enumerate(section) if x.startswith("Fix test:")), None)
    if start is None:
        return ["(the section has no Fix test line)"]
    end = next((i for i, x in enumerate(section) if x.startswith("Variants with the same rows")), None)
    return section[start:] if end is None else section[start:end + 1]


def ok_block(words):
    """The whole fix test block of a request whose result is ok with ROW1 and ROW2 and the variant 2 matching: the line, the rows and the match line."""
    return ([f"Fix test: status `ok`, {words}", "", "Rows of the harness:", ""] + HARNESS_ROWS
            + ["", "Variants with the same rows as the original: `2`."])


@case("the-section-of-a-request-that-was-not-approved-does-not-say-its-fix-test-ran-now", "a_result_for_a_request_that_was_not_approved_says_run_now",
      "the_harness_rows_are_left_out_for_a_request_that_was_not_approved")
def _():
    """#445: a rejected request with an ok result keeps the rows of the harness and its match line, and only the words after the status change."""
    problems = []
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 3)]
    a, b = [r["request_id"] for r, _ in reqs]
    out, md, js = fixes(reqs, [decision(a, "rejected", approver="tester", answered_at="2026-01-15T07:00:00.000000Z"),
                               decision(b, "approved", approver="tester", answered_at="2026-01-15T07:01:00.000000Z")],
                        [{"request_id": a, "fix_test": fix_test_output(a)}, {"request_id": b, "fix_test": fix_test_output(b)}])
    for label, n, outcome, words in (("the rejected request", 1, "rejected", NOT_APPROVED_WORDS), ("the approved request", 2, "approved", "run now.")):
        expect(problems, f"{label}: the fix test block", fix_test_lines(md, n, outcome), ok_block(words))
    return problems


@case("the-section-of-each-request-with-a-result-that-was-not-approved-does-not-say-its-fix-test-ran-now",
      "a_result_for_an_expired_or_invalid_request_says_run_now", "a_fix_test_part_is_left_out_for_an_expired_request",
      "a_match_line_is_left_out_for_an_expired_request", "the_new_words_are_written_for_rejected_expired_and_invalid_only",
      "the_harness_rows_are_left_out_for_a_request_that_was_not_approved")
def _():
    """#467: the words that follow the status for a result given for a request that was not approved are the same for each outcome that is not
    approved: expired, invalid, waiting, an outcome that is not known and no decision. Each request is read from its own section (field-2, PR 580)."""
    problems = []
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 6)]
    ids = [r["request_id"] for r, _ in reqs]
    # the fourth request has an outcome that is not known, and the fifth has no decision, so its outcome is `no decision`
    out, md, js = fixes(reqs, [decision(ids[0], "expired", ["no answer came before 2026-01-15T08:30:00Z"]),
                               decision(ids[1], "invalid", ["the token is not signed for this payload"]),
                               decision(ids[2], "waiting", ["the deadline is not reached"]),
                               decision(ids[3], "maybe")],
                        [{"request_id": i, "fix_test": fix_test_output(i)} for i in ids])
    expect(problems, "the answer", (out["status"], out["outcomes"]),
           ("ok", {ids[0]: "expired", ids[1]: "invalid", ids[2]: "waiting", ids[3]: "unknown", ids[4]: "no decision"}))
    for n, outcome in enumerate(("expired", "invalid", "waiting", "unknown", "no decision"), 1):
        expect(problems, f"the {outcome} request: the fix test block", fix_test_lines(md, n, outcome), ok_block(NOT_APPROVED_WORDS))
    return problems


@case("the-section-of-a-rejected-request-whose-result-was-stored-earlier-does-not-say-so", "a_stored_result_for_a_rejected_request_says_it_was_stored_earlier")
def _():
    """#467: a result with already_done for a rejected request says that it was given for a request that was not approved, and nothing about an earlier run."""
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    a = reqs[0][0]["request_id"]
    out, md, js = fixes(reqs, [decision(a, "rejected", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": a, "fix_test": fix_test_output(a, already_done=True)}])
    expect(problems, "the fix test block", fix_test_lines(md, 1, "rejected"), ok_block(NOT_APPROVED_WORDS))
    return problems


@case("the-section-of-an-approved-request-whose-fix-test-gave-error-does-not-say-it-was-not-approved", "an_approved_request_whose_fix_test_gave_error_says_it_was_not_approved")
def _():
    """#467: the words come from the outcome of the request, so an approved request whose fix test gave error has the words of an approved one."""
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    a = reqs[0][0]["request_id"]
    out, md, js = fixes(reqs, [decision(a, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": a, "fix_test": {"status": "error", "continue": False, "already_done": False, "reasons": ["the harness stopped"],
                                                       "variants": [], "matching": []}}])
    expect(problems, "the entry", (js["entries"][0]["outcome"], js["entries"][0]["status"]), ("approved", "error"))
    expect(problems, "the fix test line, its reason and the match line", fix_test_lines(md, 1, "approved"),
           ["Fix test: status `error`, run now.", "", "- `the harness stopped`", "", "Variants with the same rows as the original: none."])
    return problems


@case("a-fix-test-that-says-ok-with-no-variants-is-an-error", "an_ok_with_no_variants_reads_as_no_match")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    out, md, js = fixes(reqs, [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": rid, "fix_test": {"status": "ok", "continue": True, "matching": [2]}}])
    expect(problems, "the entry", (js["entries"][0]["status"], js["entries"][0]["fix_test"]["reasons"], js["entries"][0]["fix_test"]["continue"]),
           ("error", ["the fix test said ok and gave no variants"], False))
    return problems


def refused(requests, decisions, fix_tests, decide=None, **more):
    out, md, js = fixes(requests, decisions, fix_tests, decide=decide, **more)
    return out["status"], out["continue"], out["messages"], md is None


@case("a-decision-for-a-request-that-is-not-in-the-file-or-given-twice-is-refused", "a_decision_for_another_request_is_ignored",
      "two_decisions_for_a_request_are_taken_as_the_last")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    expect(problems, "another request", refused(reqs, [decision(rid, "expired"), decision("other", "expired")], []),
           ("precondition", False, ["decision 2 is for the request 'other', which is not in the approval file"], True))
    expect(problems, "twice", refused(reqs, [decision(rid, "expired"), decision(rid, "rejected")], []),
           ("precondition", False, [f"two decisions are for the request {rid!r}"], True))
    expect(problems, "not an object", refused(reqs, ["x"], []),
           ("precondition", False, ["decision 1 is not an object with a request_id that is text"], True))
    return problems


@case("a-fix-test-for-a-request-that-is-not-in-the-file-or-given-twice-is-refused", "a_fix_test_for_another_request_is_ignored",
      "two_fix_tests_for_a_request_are_taken_as_the_last")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    ds = [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")]
    expect(problems, "another request", refused(reqs, ds, [{"request_id": "other", "fix_test": fix_test_output("other")}]),
           ("precondition", False, ["fix_tests entry 1 is for the request 'other', which is not in the approval file"], True))
    expect(problems, "twice", refused(reqs, ds, [{"request_id": rid, "fix_test": fix_test_output(rid)}] * 2),
           ("precondition", False, [f"two fix_tests entries are for the request {rid!r}"], True))
    expect(problems, "not a list", refused(reqs, ds, {"x": 1}), ("precondition", False, ["fix_tests must be a list"], True))
    expect(problems, "no fix_test", refused(reqs, ds, [{"request_id": rid}]),
           ("precondition", False, ["fix_tests entry 1 is not an object with a request_id that is text and a fix_test"], True))
    return problems


@case("a-fix-test-output-for-another-request-than-its-entry-is-refused", "an_output_for_another_request_is_accepted")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    ds = [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")]
    expect(problems, "mismatch", refused(reqs, ds, [{"request_id": rid, "fix_test": fix_test_output("another")}]),
           ("precondition", False, [f"fix_tests entry 1 is for the request {rid!r}, and its fix test output is for another request"], True))
    return problems


@case("the-fixes-need-the-approval-file-and-a-decide-object-and-a-decisions-list", "a_missing_approval_file_is_ignored")
def _():
    problems = []
    expect(problems, "no file", refused(None, [], []),
           ("precondition", False, [f"the approval file {KEY}.approval.json is not in the report folder"], True))
    reqs = [request("cpu_regression-test-server-1")]
    expect(problems, "decide not an object", refused(reqs, [], [], decide="no"),
           ("precondition", False, ["decide must be the output of the approval decide step"], True))
    expect(problems, "decisions not a list", refused(reqs, [], [], decide={"status": "ok", "decisions": "x"}),
           ("precondition", False, ["decide.decisions must be a list"], True))
    return problems


@case("an-unknown-mode-writes-nothing", "an_unknown_mode_writes_the_report")
def _():
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        out = write_report.run(dict(copy.deepcopy(FULL), mode="fix"), CONFIG, report_dir=tmp)
        expect(problems, "the answer", (out["status"], out["continue"], out["messages"]),
               ("precondition", False, ["mode must be report or fixes, not 'fix'"]))
        expect(problems, "the folder", sorted(p.name for p in Path(tmp).iterdir()), [])
    return problems


@case("the-fixes-sit-beside-the-report-and-claim-their-own-key", "the_fixes_files_are_named_like_the_report",
      "the_fixes_claim_is_the_claim_of_the_report")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")
        report_out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
        (Path(tmp) / f"{KEY}.claim").write_text("", encoding="utf-8")  # the claim of a report write that is running
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []}
        out = write_report.run(doc, CONFIG, report_dir=tmp)
        expect(problems, "the fixes are written while the report claim is held", (out["status"], out["written"]), ("ok", True))
        expect(problems, "the files", sorted(p.name for p in Path(tmp).iterdir()),
               sorted([f"{KEY}.approval.json", f"{KEY}.claim", f"{KEY}.fixes.json", f"{KEY}.fixes.md", f"{KEY}.json", f"{KEY}.md"]))
        expect(problems, "the report is the report", Path(report_out["md_path"]).read_text(encoding="utf-8").startswith("# Morning check"), True)
    return problems


@case("a-second-fixes-write-changes-nothing-and-says-the-outcomes-on-disk", "the_outcomes_of_the_new_input_are_given_when_it_differs")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")

        def write(outcome, run_at):
            doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY, "run_at": run_at, "decide": {"status": "ok", "decisions": [decision(rid, outcome)]},
                   "fix_tests": []}
            return write_report.run(doc, CONFIG, report_dir=tmp)
        first = write("expired", "2026-01-15T09:00:00Z")
        before = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
        same = write("expired", "2026-01-15T10:00:00Z")
        expect(problems, "the same record", (same["status"], same["continue"], same["already_written"], same["differs"]), ("ok", True, True, False))
        other = write("rejected", "2026-01-15T11:00:00Z")
        expect(problems, "another record", (other["status"], other["continue"], other["written"], other["differs"], other["outcomes"]),
               ("ok", False, False, True, {rid: "expired"}))
        expect(problems, "nothing changed", before, {p.name: p.read_bytes() for p in Path(tmp).iterdir()})
        expect(problems, "the first", first["written"], True)
    return problems


@case("the-text-of-a-fix-test-shows-as-text", "the_harness_rows_are_left_out")
def _():
    problems = []
    image = "![x](https://example.com/p.png?d=SECRET)"
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    row = dict(ROW2, variant_name=image, results_match="error", error_message="it said ``" + image)
    test = fix_test_output(rid, variants=[ROW1, row], reasons=[image], matching=[])
    out, md, js = fixes(reqs, [decision(rid, "approved", approver=image, answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": rid, "fix_test": test}])
    lines = md.split("\n")
    expect(problems, "a reason", f"- `{image}`" in lines, True)
    expect(problems, "the approver", f"Answered by `{image}` at `2026-01-15T07:00:00.000000Z`." in lines, True)
    expect(problems, "the rows are between two fences", lines[lines.index("Rows of the harness:") + 2], "```")
    return problems

# ----------------------------------------------------------------------------- the run key, the lone file, the sign line (field-1 on #83)

def folder_state(folder):
    return {p.name: p.read_bytes() for p in Path(folder).iterdir()}


KEY_MESSAGE = ["run_key must be 1 to 80 letters, digits, underscores or hyphens"]


@case("a-run-key-that-names-another-file-of-the-engine-is-a-precondition-and-writes-nothing", "a_run_key_with_a_dot_is_accepted")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        before = folder_state(tmp)
        for key in ("2026-01-15T06Z.x", f"{KEY}.approval", f"{KEY}.fixes", f"{KEY}.fix-{rid}", f"{KEY}.claim", f"{KEY}.approval-requests"):
            report_doc = dict(copy.deepcopy(FULL), run_key=key)
            fixes_doc = {"mode": "fixes", "resume_url": URL, "run_key": key, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []}
            for label, doc in (("report", report_doc), ("fixes", fixes_doc)):
                out = write_report.run(doc, CONFIG, report_dir=tmp)
                expect(problems, f"{label} {key}", (out["status"], out["continue"], out["messages"]), ("precondition", False, KEY_MESSAGE))
                expect(problems, f"{label} {key}: the folder and the approval file", folder_state(tmp), before)
    return problems


def lone_file_answer(mode, which):
    """(the answer, the name of the lone file, the folder before, the folder after) of a write whose pair has only the md or only the json."""
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")
        doc = (copy.deepcopy(FULL) if mode == "report"
               else {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []})
        first = write_report.run(doc, CONFIG, report_dir=tmp)
        kept, gone = (first["md_path"], first["json_path"]) if which == "md" else (first["json_path"], first["md_path"])
        Path(gone).unlink()
        Path(kept).write_text("a file that is not ours to replace\n", encoding="utf-8")
        before = folder_state(tmp)
        out = write_report.run(doc, CONFIG, report_dir=tmp)
        return out, Path(kept).name, before, folder_state(tmp)


def lone_message(what, name, which):
    why = ("Only a retry of the same input completes a pair, and a new run of the night has another run_at. " if which == "json"
           else "The json is written first, so a lone md is not the file of an earlier write of this step. ")
    return (f"{what} for run key {KEY} has only {name} on disk, so nothing was written and nothing was replaced. "
            f"{why}Move {name} out of the report folder and run again")


def lone_file_problems(which):
    problems = []
    for mode, what, unknown in (("report", "a report", {"verdicts": None, "cost_usd": None}), ("fixes", "a fixes report", {"outcomes": None})):
        out, name, before, after = lone_file_answer(mode, which)
        message = lone_message(what, name, which)
        expect(problems, f"{mode} answer", {k: out[k] for k in ("status", "continue", "written", "already_written", "differs", "messages", *unknown)},
               {"status": "error", "continue": False, "written": False, "already_written": False, "differs": False, "messages": [message], **unknown})
        expect(problems, f"{mode} folder", after, before)
    return problems


def completion_problems(which):
    problems = []
    for mode in ("report", "fixes"):
        reqs = [request("cpu_regression-test-server-1")]
        rid = reqs[0][0]["request_id"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")
            doc = (copy.deepcopy(FULL) if mode == "report"
                   else {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []})
            first = write_report.run(doc, CONFIG, report_dir=tmp)
            whole = folder_state(tmp)
            Path(first["md_path"]).unlink()
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            expect(problems, f"{mode} answer", (out["status"], out["continue"], out["written"], out["already_written"], out["differs"], out["messages"]),
                   ("ok", True, True, False, False, []))
            expect(problems, f"{mode} folder", folder_state(tmp), whole)
    return problems


@case("a-pair-with-only-the-json-on-disk-that-this-run-would-write-is-completed", "a_lone_file_that_is_equal_is_refused")
def _():
    return completion_problems("json")


@case("a-lone-md-is-not-completed-even-when-it-is-the-md-of-this-run", "a_lone_md_of_this_run_is_completed")
def _():
    problems = []
    for mode, what, unknown in (("report", "a report", {"verdicts": None, "cost_usd": None}), ("fixes", "a fixes report", {"outcomes": None})):
        reqs = [request("cpu_regression-test-server-1")]
        rid = reqs[0][0]["request_id"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")
            doc = (copy.deepcopy(FULL) if mode == "report"
                   else {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []})
            first = write_report.run(doc, CONFIG, report_dir=tmp)
            Path(first["json_path"]).unlink()
            before = folder_state(tmp)
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            expect(problems, f"{mode} answer", {k: out[k] for k in ("status", "continue", "written", "messages", *unknown)},
                   {"status": "error", "continue": False, "written": False, "messages": [lone_message(what, Path(first["md_path"]).name, "md")], **unknown})
            expect(problems, f"{mode} folder", folder_state(tmp), before)
    return problems


@case("a-lone-md-of-a-run-with-another-cost-is-not-completed-by-a-run-with-the-same-md", "a_lone_md_of_this_run_is_completed",
      "a_lone_file_of_the_pair_is_replaced")
def _():
    # The Markdown shows the cost with four decimals, so a cost that differs by 0.00001 changes the JSON and not the md (field-1 on #83).
    problems = []
    other = copy.deepcopy(FULL)
    other["investigations"][0]["investigation"]["cost_usd"] += 0.00001
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as alone:
        a = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
        b_alone = write_report.run(other, CONFIG, report_dir=alone)
        expect(problems, "the two inputs give the same md", Path(a["md_path"]).read_bytes(), Path(b_alone["md_path"]).read_bytes())
        expect(problems, "and another json", Path(a["json_path"]).read_bytes() == Path(b_alone["json_path"]).read_bytes(), False)
        Path(a["json_path"]).unlink()
        before = folder_state(tmp)
        out = write_report.run(other, CONFIG, report_dir=tmp)
        expect(problems, "answer", (out["status"], out["continue"], out["written"], out["messages"]),
               ("error", False, False, [lone_message("a report", Path(a["md_path"]).name, "md")]))
        expect(problems, "folder", folder_state(tmp), before)
    return problems


@case("a-write-killed-after-the-json-leaves-the-json-and-the-same-input-completes-it", "the_md_is_written_before_the_json")
def _():
    problems = []
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as clean:
        whole = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=clean)
        want = folder_state(clean)
        calls = []
        real = write_report.atomic_write

        def killed_after_the_first_file(path, text):
            calls.append(path.suffix)
            if len(calls) == 2:
                raise OSError("killed")
            return real(path, text)
        with mock.patch.object(write_report, "atomic_write", killed_after_the_first_file):
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
        expect(problems, "the killed write", (out["status"], out["written"]), ("error", False))
        expect(problems, "the file that is left is the json", sorted(p.name for p in Path(tmp).iterdir() if not p.name.endswith(".claim")),
               [Path(whole["json_path"]).name])
        again = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
        expect(problems, "the retry", (again["status"], again["continue"], again["written"], again["messages"]), ("ok", True, True, []))
        expect(problems, "the folder is the pair", folder_state(tmp), want)
    return problems


@case("a-pair-with-only-the-md-on-disk-is-not-written-and-the-md-is-not-replaced", "a_lone_file_of_the_pair_is_replaced")
def _():
    return lone_file_problems("md")


@case("a-pair-with-only-the-json-on-disk-is-not-written-and-the-json-is-not-replaced", "a_lone_file_of_the_pair_is_replaced")
def _():
    return lone_file_problems("json")


@case("the-sign-line-names-the-signer-and-the-approval-file-of-the-shipped-config", "the_sign_line_names_the_reports_folder_under_the_repo_root",
      "the_sign_line_names_the_folder_of_the_config_and_not_the_report_dir", "the_sign_line_has_no_approver", "the_name_of_the_approver_is_not_in_double_quotes")
def _():
    problems = []
    folder = cb.MC / CONFIG["report_dir"]
    expect(problems, "shipped config", write_report.sign_command_of(KEY, CONFIG), sign_line(folder))
    with tempfile.TemporaryDirectory() as tmp:
        expect(problems, "another report_dir", write_report.sign_command_of(KEY, CONFIG, tmp), sign_line(tmp))
        expect(problems, "the folder of a config that is not reports", write_report.sign_command_of(KEY, dict(CONFIG, report_dir=tmp)), sign_line(tmp))
    expect(problems, "the signer is a file", SIGNER.is_file(), True)
    expect(problems, "both paths are absolute", (SIGNER.is_absolute(), Path(folder).is_absolute()), (True, True))
    return problems


@case("a-decide-step-that-did-not-finish-gives-no-approved-entry", "an_approved_entry_stays_ok_when_the_decide_step_did_not_finish")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    ds = [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")]
    tests = [{"request_id": rid, "fix_test": fix_test_output(rid)}]
    for messages, reasons in ((["the key owner could not be read"], ["the key owner could not be read"]),
                              ([], ["the approval step did not finish (error)"])):
        decide = {"status": "error", "continue": False, "messages": messages, "decisions": ds, "approved": []}
        out, md, js = fixes(reqs, ds, tests, decide=decide)
        e = js["entries"][0]
        expect(problems, f"entry {messages}", (e["outcome"], e["status"], e["reasons"]), ("approved", "error", reasons))
    out, md, js = fixes(reqs, ds, tests, decide={"status": "empty", "continue": True, "messages": [], "decisions": ds, "approved": []})
    expect(problems, "an empty decide step is not an error", js["entries"][0]["status"], "ok")
    return problems


def only_entry(variants, matching, **more):
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    test = {"status": "ok", "continue": True, "already_done": False, "reasons": [], "variants": variants, "matching": matching, **more}
    out, md, js = fixes(reqs, [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                        [{"request_id": rid, "fix_test": test}])
    return js["entries"][0], md


MATCHED = "- Fix tests with at least one variant that returned the same rows as the original: {}."


@case("an-ok-fix-test-with-an-empty-variants-list-or-a-non-object-in-it-is-an-error", "an_empty_variants_list_is_kept_as_ok",
      "a_variants_list_with_a_non_object_is_kept_as_ok")
def _():
    problems = []
    for label, variants in (("empty", []), ("a string", [ROW1, "x"]), ("only a number", [3]), ("a null", [None, ROW2])):
        e, md = only_entry(variants, [])
        expect(problems, f"{label}: entry", (e["status"], e["fix_test"]["status"], e["fix_test"]["continue"], e["fix_test"]["reasons"]),
               ("error", "error", False, ["the fix test said ok and gave no variants"]))
        expect(problems, f"{label}: the count", MATCHED.format(0) in md.split("\n"), True)
    return problems


@case("a-matching-name-with-no-variant-is-an-error-and-is-not-counted", "a_matching_name_with_no_variant_is_a_match")
def _():
    problems = []
    e, md = only_entry([ROW1, ROW2], [99, 2])
    expect(problems, "entry", (e["status"], e["fix_test"]["continue"], e["fix_test"]["reasons"]),
           ("error", False, ["the fix test named the matching variant '99', which is not in its variants"]))
    expect(problems, "the count", MATCHED.format(0) in md.split("\n"), True)
    e, md = only_entry([ROW1, ROW2], [True])
    expect(problems, "a boolean is not a variant id", (e["status"], e["fix_test"]["reasons"]),
           ("error", ["the fix test named the matching variant 'True', which is not in its variants"]))
    e, md = only_entry([ROW1, ROW2], [2])
    expect(problems, "a match", (e["status"], e["fix_test"]["continue"]), ("ok", True))
    expect(problems, "the count of a match", MATCHED.format(1) in md.split("\n"), True)
    return problems


@case("a-continue-with-no-matching-name-is-not-counted-as-a-match", "a_continue_with_no_matching_name_is_counted")
def _():
    problems = []
    e, md = only_entry([ROW1, ROW2], [])
    expect(problems, "entry", (e["status"], e["fix_test"]["continue"]), ("ok", True))
    expect(problems, "the count", MATCHED.format(0) in md.split("\n"), True)
    return problems


@case("an-approver-or-a-time-that-is-not-text-is-not-printed", "a_non_text_approver_or_time_is_printed")
def _():
    problems = []
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    for approver, answered_at, line in (([1], None, None), (None, None, None), ({"a": 1}, 5, None), ("tester", None, "Answered by `tester`."),
                                        (7, "2026-01-15T07:00:00Z", "Answered at `2026-01-15T07:00:00Z`."),
                                        ("tester", "2026-01-15T07:00:00Z", "Answered by `tester` at `2026-01-15T07:00:00Z`.")):
        out, md, js = fixes(reqs, [decision(rid, "rejected", approver=approver, answered_at=answered_at)], [])
        said = [x for x in md.split("\n") if x.startswith("Answered")]
        expect(problems, f"{approver!r} {answered_at!r}", said, [line] if line else [])
    return problems


@case("extra-keys-in-the-approval-file-and-its-requests-are-ignored-as-the-signer-ignores-them")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    doc = approval_doc([a])
    doc["status"], doc["decision"] = "approved", "approved"
    doc["requests"][0].update(approved=True, state="approved")
    out, md, js = report({"status": "ok", "continue": True}, {f"{KEY}.approval.json": doc})
    expect(problems, "section", section(md), ["", INTRO, "", *shown(a[0], a[1], "cpu_regression-test-server-1", sign_line(Path(out["md_path"]).parent))])
    expect(problems, "the status", (js["approvals"]["status"], js["approvals"]["reasons"]), ("ok", []))
    return problems


def deep_approval_text():
    """A valid approval file with one extra key that holds 100000 nested lists. Whether json.loads refuses it depends on the Python
    version and the stack, and no step relies on how deep it reads (#122). The case that reads it as it is holds only that the report
    is written with no crash. The cases that need the refusal make json.loads raise for this one text (read_too_deep)."""
    body = json.dumps(approval_doc([request("cpu_regression-test-server-1")]))
    return body[:-1] + ', "extra": ' + "[" * 100000 + "]" * 100000 + "}"


@contextlib.contextmanager
def read_too_deep(text):
    """json.loads raises RecursionError for this one text and reads every other as it does, on every Python version. Yields the list of
    the calls that raised."""
    real = json.loads
    raised = []

    def too_deep(source, *args, **kwargs):
        if source == text:
            raised.append(source)
            raise RecursionError("test")
        return real(source, *args, **kwargs)

    with mock.patch.object(json, "loads", too_deep):
        yield raised


@contextlib.contextmanager
def check_too_deep(text):
    """The signer's check of the approval file raises RecursionError, on every Python version. Yields the list of the calls that raised."""
    raised = []

    def too_deep(document, *args, **kwargs):
        raised.append(document)
        raise RecursionError("test")

    with mock.patch.object(write_report.sign_approval, "file_problems", too_deep):
        yield raised


def too_deep_problems(double, reason):
    """The report is written with a section error, and the fixes mode answers a precondition, when `double` makes the reading or the check of a
    valid approval file raise RecursionError. `reason` is the one message of both."""
    problems = []
    text = json.dumps(approval_doc([request("cpu_regression-test-server-1")]))
    with double(text) as raised:
        out, md, js = report({"status": "ok", "continue": True, "no_request": []}, {f"{KEY}.approval.json": text})
    expect(problems, "the error was raised once for the report", len(raised), 1)
    expect(problems, "the report is written", (out["status"], out["written"], out["messages"]), ("ok", True, []))
    expect(problems, "json", (js["approvals"]["status"], js["approvals"]["reasons"], js["approvals"]["requests"]),
           ("error", [reason.format(KEY)], []))
    expect(problems, "section", section(md), ["", "Fix approvals did not finish: `error`", "", f"- `{reason.format(KEY)}`", "",
                                              "No request was read, so it is not known whether a fix waits.", ""])
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(text, encoding="utf-8")
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": []}, "fix_tests": []}
        with double(text) as raised:
            fixed = write_report.run(doc, CONFIG, report_dir=tmp)
        expect(problems, "the error was raised once for the fixes mode", len(raised), 1)
        expect(problems, "fixes", (fixed["status"], fixed["continue"], fixed["messages"]), ("precondition", False, [reason.format(KEY)]))
        expect(problems, "fixes folder", sorted(p.name for p in Path(tmp).iterdir()), [f"{KEY}.approval.json"])
    return problems


@case("an-approval-file-that-json-cannot-read-for-depth-is-a-section-error-and-the-report-is-still-written", "a_file_nested_too_deep_stops_the_report")
def _():
    return too_deep_problems(read_too_deep, "the approval file {}.approval.json cannot be read as JSON")


@case("an-approval-file-that-the-signer-check-cannot-finish-for-depth-is-a-section-error-and-the-report-is-still-written",
      "a_check_that_is_too_deep_stops_the_report")
def _():
    return too_deep_problems(check_too_deep, "the approval file {}.approval.json cannot be checked, because it does not have the shape of an approval file")


@case("an-approval-file-nested-100000-levels-does-not-stop-the-report")
def _():
    """Whether the file is read depends on the Python version, so the case claims only that the report is written, with no crash, and says
    nothing of the section."""
    problems = []
    out, md, js = report({"status": "ok", "continue": True, "no_request": []}, {f"{KEY}.approval.json": deep_approval_text()})
    expect(problems, "the report is written", (out["status"], out["written"], out["messages"]), ("ok", True, []))
    expect(problems, "the section is there", HEAD in md.split("\n"), True)
    expect(problems, "json has the section", "approvals" in js, True)
    return problems


def lone_file_of_another_run_at(mode, which):
    """(the second answer, the name of the lone file, the folder before, the folder after): the first write was at 07:00, one of its two
    files is gone, and the second write is at 07:30, a new run of the same night."""
    reqs = [request("cpu_regression-test-server-1")]
    rid = reqs[0][0]["request_id"]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc(reqs)), encoding="utf-8")
        base = (copy.deepcopy(FULL) if mode == "report"
                else {"mode": "fixes", "resume_url": URL, "run_key": KEY, "decide": {"status": "ok", "decisions": [decision(rid, "expired")]}, "fix_tests": []})
        first = write_report.run(dict(base, run_at="2026-01-15T07:00:00Z"), CONFIG, report_dir=tmp)
        kept, gone = (first["md_path"], first["json_path"]) if which == "md" else (first["json_path"], first["md_path"])
        Path(gone).unlink()
        before = folder_state(tmp)
        out = write_report.run(dict(base, run_at="2026-01-15T07:30:00Z"), CONFIG, report_dir=tmp)
        return out, Path(kept).name, before, folder_state(tmp)


def another_run_at_problems(which):
    problems = []
    for mode, what, unknown in (("report", "a report", {"verdicts": None, "cost_usd": None}), ("fixes", "a fixes report", {"outcomes": None})):
        out, name, before, after = lone_file_of_another_run_at(mode, which)
        message = lone_message(what, name, which)
        expect(problems, f"{mode} answer", {k: out[k] for k in ("status", "continue", "written", "already_written", "differs", "messages", *unknown)},
               {"status": "error", "continue": False, "written": False, "already_written": False, "differs": False, "messages": [message], **unknown})
        expect(problems, f"{mode} folder", after, before)
    return problems


@case("a-lone-md-of-an-earlier-run-at-is-not-completed-by-a-new-run-of-the-night", "a_lone_file_of_the_pair_is_replaced")
def _():
    return another_run_at_problems("md")


@case("a-lone-json-of-an-earlier-run-at-is-not-completed-by-a-new-run-of-the-night", "a_lone_file_is_compared_without_its_run_at")
def _():
    return another_run_at_problems("json")


@case("an-ok-with-no-continue-true-is-an-error-and-not-a-quiet-night", "an_ok_with_no_continue_reads_as_a_quiet_night")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    reason = "the approval step gave status ok without continue true"
    for label, given in (("no continue", {"status": "ok"}), ("continue false", {"status": "ok", "continue": False}),
                         ("continue the text true", {"status": "ok", "continue": "true"})):
        out, md, js = report(given, {f"{KEY}.approval.json": approval_doc([a])})
        expect(problems, f"{label}: json", (js["approvals"]["status"], js["approvals"]["reasons"], js["approvals"]["requests"]), ("error", [reason], []))
        expect(problems, f"{label}: section", section(md), ["", "Fix approvals did not finish: `error`", "", f"- `{reason}`", "",
                                                           "No request was read, so it is not known whether a fix waits.", ""])
    return problems


@case("a-sign-line-is-shown-whole-when-the-folder-name-has-two-spaces", "the_sign_line_squeezes_spaces")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "a  b"
        folder.mkdir()
        (folder / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        out = write_report.run(dict(copy.deepcopy(FULL), approvals={"status": "ok", "continue": True}), CONFIG, report_dir=str(folder))
        md = Path(out["md_path"]).read_text(encoding="utf-8")
        js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        sign = sign_line(folder)
        expect(problems, "the line has the two spaces", "a  b" in sign, True)
        expect(problems, "json", [q["sign_command"] for q in js["approvals"]["requests"]], [sign])
        expect(problems, "section", section(md), ["", INTRO, "", *shown(a[0], a[1], "cpu_regression-test-server-1", sign)])
    return problems


@case("a-sign-line-of-more-than-1000-characters-is-shown-whole", "the_sign_line_is_cut_at_1000_characters")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    sign = 'python "' + "/x" * 600 + '"'
    section_in = {"ran": True, "status": "ok", "reasons": [], "expires_at": a[1], "no_request": [],
                  "requests": [{"request_id": a[0]["request_id"], "finding_id": "cpu_regression-test-server-1", "shows": a[0]["shows"],
                                "expires_at": a[1], "sign_command": sign}]}
    lines = write_report.render_approvals(section_in)
    expect(problems, "the line", [x for x in lines if x.startswith("python ")], [sign])
    expect(problems, "the line is longer than the cut", len(sign) > 1000, True)
    return problems


@case("the-same-night-from-another-report-folder-is-the-same-report", "the_sign_line_is_compared_with_the_report")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    doc = dict(copy.deepcopy(FULL), approvals={"status": "ok", "continue": True})
    with tempfile.TemporaryDirectory() as tmp:
        one, two, three = Path(tmp) / "one", Path(tmp) / "two", Path(tmp) / "three"
        for folder in (one, two, three):
            folder.mkdir()
            (folder / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        first = write_report.run(doc, CONFIG, report_dir=str(one))
        disk_md, disk_js = Path(first["md_path"]).read_text(encoding="utf-8"), Path(first["json_path"]).read_text(encoding="utf-8")
        second = write_report.run(doc, CONFIG, report_dir=str(two))
        new_md, new_js = Path(second["md_path"]).read_text(encoding="utf-8"), Path(second["json_path"]).read_text(encoding="utf-8")
        expect(problems, "the two sign lines are not the same text", disk_js != new_js, True)
        expect(problems, "the same report", write_report.same_report(disk_md, disk_js, new_md, new_js), True)
        other = write_report.run(dict(doc, approvals={"status": "ok", "continue": True, "no_request": [{"finding_id": "x", "reason": "another"}]}),
                                 CONFIG, report_dir=str(three))
        expect(problems, "a report that differs in what it says is not the same",
               write_report.same_report(disk_md, disk_js, Path(other["md_path"]).read_text(encoding="utf-8"),
                                        Path(other["json_path"]).read_text(encoding="utf-8")), False)
    return problems


@case("requests-that-wait-under-a-build-status-that-is-not-ok-say-the-approvals-are-incomplete", "an_incomplete_build_with_requests_reads_as_not_finished")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    approvals = {"status": "unavailable", "continue": True, "messages": ["the number check of a finding could not run"], "no_request": []}
    out, md, js = report(approvals, {f"{KEY}.approval.json": approval_doc([a])})
    expect(problems, "section", section(md), ["", "Fix approvals are incomplete: `unavailable`", "", "- `the number check of a finding could not run`", "", INTRO, "",
                                              *shown(a[0], a[1], "cpu_regression-test-server-1", sign_line(Path(out["md_path"]).parent))])
    expect(problems, "json", (js["approvals"]["status"], len(js["approvals"]["requests"])), ("unavailable", 1))
    return problems



# ------------------------------------------------------------------------------------------- a rerun of the night (#153)

USED = "this approval was already used once"
OTHER_URL = "http://127.0.0.1:5678/webhook-waiting/2"


def stored_text(r, **more):
    return json.dumps(fix_test_output(r["request_id"], payload_hash=r["payload_hash"], **more))


def earlier_reason(name):
    return f"the fix test result is read from {name}, which an earlier run of the night stored"


@case("a-rerun-reads-the-fix-test-result-that-an-earlier-run-stored", "the_stored_result_is_not_read", "the_earlier_run_mark_is_left_out",
      "a_stored_result_is_left_out_of_the_count", "a_stored_result_of_an_approved_request_says_run_now")
def _():
    """The first case of #153: the fixes write failed once, so the rerun's decide step says invalid for the approval that the fix test used."""
    problems = []
    a, b = request("cpu_regression-test-server-1"), request("cpu_regression-test-server-2", sql="SELECT 2 AS x;")
    ids = [a[0]["request_id"], b[0]["request_id"]]
    name = f"{KEY}.fix-{ids[0]}.json"
    out, md, js = fixes([a, b], [decision(ids[0], "invalid", [USED]), decision(ids[1], "invalid", [USED])], [], stored={name: stored_text(a[0])})
    expect(problems, "the answer", (out["status"], out["continue"], out["written"], out["outcomes"]), ("ok", True, True, {ids[0]: "approved", ids[1]: "invalid"}))
    kept = {"status": "ok", "continue": True, "already_done": True, "reasons": [], "matching": [2], "variants": [ROW1, ROW2]}
    expect(problems, "the request with a stored result", js["entries"][0],
           {"request_id": ids[0], "finding_id": "cpu_regression-test-server-1", "outcome": "approved", "status": "ok",
            "reasons": [USED, earlier_reason(name)], "approver": None, "answered_at": None, "fix_test": kept, "earlier_run": True})
    expect(problems, "the request with none", js["entries"][1],
           {"request_id": ids[1], "finding_id": "cpu_regression-test-server-2", "outcome": "invalid", "status": "precondition",
            "reasons": [USED], "approver": None, "answered_at": None, "fix_test": None})
    lines = md.split("\n")
    expect(problems, "the counts", [x for x in lines if x.startswith("- Requests:")],
           ["- Requests: 2. Approved: 1, rejected: 0, expired: 0, waiting: 0, invalid: 1, with no decision or an unknown one: 0."])
    expect(problems, "the Markdown marks the result as read from an earlier run", f"- `{earlier_reason(name)}`" in lines, True)
    # #467: the fix test block of the approved request with a stored result says that it was stored earlier, not that it ran now
    expect(problems, "the fix test block of the stored result", fix_test_lines(md, 1, "approved"), ok_block("a result that was stored earlier."))
    # #445: a result stored by an earlier run is an approved request with a match, so the count says 1
    expect(problems, "the count of matches", [x for x in lines if x.startswith("- Fix tests with at least one")], [MATCHED.format(1)])
    return problems


@case("a-rerun-after-a-write-that-left-a-claim-writes-the-record-with-the-stored-result", "the_stored_result_is_not_read")
def _():
    """The third case of #153: a write that was killed left its claim and nothing else. After the operator deletes it, the rerun's decide step
    says invalid, and the record must still be the one of the night."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "results").mkdir()
        (Path(tmp) / "results" / name).write_text(stored_text(a[0]), encoding="utf-8")
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        claim = Path(tmp) / f"{KEY}.fixes.claim"
        claim.write_text("", encoding="utf-8")
        config = config_for(Path(tmp) / "results")
        ran = {"mode": "fixes", "resume_url": URL, "run_key": KEY,
               "decide": {"status": "ok", "continue": True, "messages": [], "decisions": [decision(rid, "approved", approver="tester")], "approved": []},
               "fix_tests": [{"request_id": rid, "fix_test": fix_test_output(rid)}]}
        first = write_report.run(ran, config, report_dir=tmp)
        expect(problems, "the write that finds a claim", (first["status"], first["continue"], sorted(p.name for p in Path(tmp).glob(f"{KEY}.fixes.*"))),
               ("error", False, [f"{KEY}.fixes.claim"]))
        claim.unlink()
        rerun = dict(ran, decide={"status": "ok", "continue": False, "messages": [], "decisions": [decision(rid, "invalid", [USED])], "approved": []},
                     fix_tests=[])
        second = write_report.run(rerun, config, report_dir=tmp)
        expect(problems, "the rerun", (second["status"], second["continue"], second["written"], second["outcomes"]), ("ok", True, True, {rid: "approved"}))
        entry = json.loads(Path(second["json_path"]).read_text(encoding="utf-8"))["entries"][0]
        expect(problems, "the entry", (entry["outcome"], entry["status"], entry["fix_test"]["matching"], entry["fix_test"]["already_done"], entry.get("earlier_run")),
               ("approved", "ok", [2], True, True))
    return problems


@case("a-stored-result-that-cannot-be-used-is-not-written-as-a-result", "a_stored_result_of_another_request_is_read",
      "an_unusable_stored_result_is_left_unsaid", "a_stored_file_that_holds_no_result_is_read_as_one")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    mine = dict(json.loads(stored_text(a[0])))
    wrong = lambda field: ("a stored result with another " + field, json.dumps(dict(mine, **{field: "x" * 8})),
                           f"the stored fix test result {name} is not for this request: its {field} is not this request's {field}")
    holds_no_result = f"the stored fix test result {name} holds no result, so the fix test of an earlier run did not finish or is still running"
    for label, text, reason in (wrong("run_key"), wrong("request_id"), wrong("payload_hash"),
                                ("an empty file, the claim of a fix test that was killed", "", holds_no_result),
                                ("a file that is not JSON", "{", holds_no_result),
                                ("a file with a NaN", '{"status": NaN}', holds_no_result),
                                ("a result with no status", json.dumps({k: v for k, v in mine.items() if k != "status"}), holds_no_result),
                                ("a JSON list", "[]", holds_no_result)):
        out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [], stored={name: text})
        expect(problems, f"{label}: the answer", (out["status"], out["written"], out["outcomes"]), ("ok", True, {rid: "invalid"}))
        expect(problems, label, {k: js["entries"][0].get(k) for k in ("outcome", "status", "reasons", "fix_test", "earlier_run")},
               {"outcome": "invalid", "status": "error", "reasons": [USED, reason], "fix_test": None, "earlier_run": None})
    # the result folder cannot be found, so a stored result may be there and the entry says it could not look
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        config = copy.deepcopy(CONFIG)
        missing = str(Path(tmp) / "no-settings.json")
        config["fix_test"]["settings_file"] = missing
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY,
               "decide": {"status": "ok", "decisions": [decision(rid, "invalid", [USED])]}, "fix_tests": []}
        out = write_report.run(doc, config, report_dir=tmp)
        entry = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))["entries"][0]
        expect(problems, "no settings file", (entry["outcome"], entry["status"], entry["reasons"]),
               ("invalid", "error", [USED, f"the result folder of the fix test could not be used: the fix test settings file {missing} could not be read"]))
    return problems


@case("a-request-with-a-fix-test-result-in-this-run-or-no-invalid-decision-reads-no-file", "a_stored_result_replaces_the_result_of_this_run",
      "a_stored_result_is_read_for_a_request_that_was_not_invalid")
def _():
    problems = []
    a, b = request("cpu_regression-test-server-1"), request("cpu_regression-test-server-2", sql="SELECT 2 AS x;")
    ids = [a[0]["request_id"], b[0]["request_id"]]
    # a is approved in this run with a fix test result of this run, and b is expired. Each has a stored file that must not be read.
    stored = {f"{KEY}.fix-{ids[0]}.json": stored_text(a[0], matching=[1]), f"{KEY}.fix-{ids[1]}.json": stored_text(b[0])}
    out, md, js = fixes([a, b], [decision(ids[0], "approved", approver="tester"), decision(ids[1], "expired", ["no answer came"])],
                        [{"request_id": ids[0], "fix_test": fix_test_output(ids[0])}], stored=stored)
    expect(problems, "the outcomes", out["outcomes"], {ids[0]: "approved", ids[1]: "expired"})
    expect(problems, "the result of this run", (js["entries"][0]["fix_test"]["matching"], js["entries"][0].get("earlier_run")), ([2], None))
    expect(problems, "the expired request", (js["entries"][1]["fix_test"], js["entries"][1].get("earlier_run")), (None, None))
    return problems


def stored_entry_of(rid, finding_id, name, kept, **more):
    return {"request_id": rid, "finding_id": finding_id, "outcome": "approved", "status": more.pop("status", "ok"),
            "reasons": [USED, earlier_reason(name)], "approver": None, "answered_at": None, "fix_test": kept, "earlier_run": True, **more}


@case("a-stored-result-names-no-answer-of-this-run", "the_answer_of_this_run_is_kept_on_a_stored_entry")
def _():
    """field-2's finding on PR 192: a rerun that was answered with a rejection is `invalid` for decide, with the approver of that answer.
    The record of the fix test that ran names no approver."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    out, md, js = fixes([a], [decision(rid, "invalid", [USED], approver="tester", answered_at="2026-01-15T09:00:00Z")], [],
                        stored={name: stored_text(a[0])})
    e = js["entries"][0]
    expect(problems, "the entry", (e["outcome"], e["approver"], e["answered_at"]), ("approved", None, None))
    expect(problems, "no Answered line", [x for x in md.split("\n") if x.startswith("Answered ")], [])
    return problems


@case("a-stored-fix-test-result-that-failed-is-an-error-entry-and-not-a-pass", "a_stored_failure_is_written_as_ok")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    why = ["the copy of the database could not be made"]
    out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [], stored={name: stored_text(a[0], status="error", reasons=why, variants=[], matching=[])})
    expect(problems, "the answer", (out["status"], out["written"], out["outcomes"]), ("ok", True, {rid: "approved"}))
    kept = {"status": "error", "continue": False, "already_done": True, "reasons": why, "matching": [], "variants": []}
    expect(problems, "the entry", js["entries"][0], stored_entry_of(rid, "cpu_regression-test-server-1", name, kept, status="error"))
    return problems


@case("a-nan-inside-a-stored-result-is-a-file-that-holds-no-result", "a_nan_in_a_stored_result_is_read")
def _():
    """The refusal is for a NaN in a result that is otherwise valid: read, it would reach the JSON of the record, which allows no NaN."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    text = stored_text(a[0], variants=[dict(ROW1, result_rows=float("nan")), ROW2])
    expect(problems, "the file has a NaN and is otherwise a result", ("NaN" in text, json.loads(text.replace("NaN", "0"))["status"]), (True, "ok"))
    out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [], stored={name: text})
    expect(problems, "the answer", (out["status"], out.get("written"), out.get("outcomes")), ("ok", True, {rid: "invalid"}))
    if js is None:
        return problems
    expect(problems, "the entry", (js["entries"][0]["outcome"], js["entries"][0]["status"], js["entries"][0]["reasons"], js["entries"][0]["fix_test"]),
           ("invalid", "error", [USED, f"the stored fix test result {name} holds no result, so the fix test of an earlier run did not finish or is still running"], None))
    return problems


@case("a-stored-file-that-cannot-be-read-is-an-error-entry-and-not-a-missing-file", "an_unreadable_stored_file_reads_as_no_file")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [], stored={name: None})
    expect(problems, "the answer", (out["status"], out["written"], out["outcomes"]), ("ok", True, {rid: "invalid"}))
    expect(problems, "the entry", {k: js["entries"][0].get(k) for k in ("outcome", "status", "reasons", "fix_test", "earlier_run")},
           {"outcome": "invalid", "status": "error", "reasons": [USED, f"the stored fix test result {name} could not be read"], "fix_test": None, "earlier_run": None})
    return problems


@case("an-invalid-decision-with-a-fix-test-result-in-this-run-reads-no-file", "an_invalid_request_with_a_result_in_this_run_reads_the_stored_file")
def _():
    """Two guards keep a stored file from replacing a result of this run, and each covers the other, so the case removes both: something ran that
    nobody approved, and the entry says so, whatever an earlier run stored."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [{"request_id": rid, "fix_test": fix_test_output(rid, matching=[1])}],
                        stored={name: stored_text(a[0])})
    expect(problems, "the outcomes", out["outcomes"], {rid: "invalid"})
    e = js["entries"][0]
    expect(problems, "the entry", (e["outcome"], e["status"], e["reasons"], e["fix_test"]["matching"], e["fix_test"]["already_done"], e.get("earlier_run")),
           ("invalid", "error", [USED, "a fix test result was given for a request that was not approved"], [1], False, None))
    return problems


@case("a-request-with-no-decision-reads-no-stored-file", "a_stored_result_is_read_for_a_request_with_no_decision")
def _():
    problems = []
    a, b = request("cpu_regression-test-server-1"), request("cpu_regression-test-server-2", sql="SELECT 2 AS x;")
    ids = [a[0]["request_id"], b[0]["request_id"]]
    out, md, js = fixes([a, b], [decision(ids[1], "expired", ["no answer came"])], [], stored={f"{KEY}.fix-{ids[0]}.json": stored_text(a[0])})
    e = js["entries"][0]
    expect(problems, "the request with no decision", {k: e.get(k) for k in ("outcome", "status", "reasons", "fix_test", "earlier_run")},
           {"outcome": "no decision", "status": "error", "reasons": ["the approval step gave no decision for this request"], "fix_test": None, "earlier_run": None})
    return problems


@case("a-result-folder-that-starts-with-a-tilde-is-the-home-folder", "the_result_dir_is_read_as_written")
def _():
    """The fix test expands the leading ~ of result_dir, so the stored file is in the home folder, as approval_decide reads it."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        (home / "results").mkdir(parents=True)
        (home / "results" / name).write_text(stored_text(a[0]), encoding="utf-8")
        settings = Path(tmp) / "settings.json"
        settings.write_text(json.dumps({"result_dir": "~/results"}), encoding="utf-8")
        config = copy.deepcopy(CONFIG)
        config["fix_test"]["settings_file"] = str(settings)
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY,
               "decide": {"status": "ok", "continue": True, "messages": [], "decisions": [decision(rid, "invalid", [USED])], "approved": []}, "fix_tests": []}
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            out = write_report.run(doc, config, report_dir=tmp)
        entry = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))["entries"][0]
        expect(problems, "the entry", (entry["outcome"], entry.get("earlier_run")), ("approved", True))
    return problems


@case("a-decide-step-that-did-not-finish-makes-a-stored-entry-an-error-too", "a_stored_entry_is_trusted_when_the_decide_step_did_not_finish")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    kept = {"status": "ok", "continue": True, "already_done": True, "reasons": [], "matching": [2], "variants": [ROW1, ROW2]}
    for messages, last in ((["the key owner could not be read"], "the key owner could not be read"), ([], "the approval step did not finish (error)")):
        decide = {"status": "error", "continue": False, "messages": messages, "decisions": [decision(rid, "invalid", [USED])], "approved": []}
        out, md, js = fixes([a], None, [], decide=decide, stored={name: stored_text(a[0])})
        expect(problems, f"the entry {messages}", js["entries"][0],
               dict(stored_entry_of(rid, "cpu_regression-test-server-1", name, kept, status="error"), reasons=[USED, earlier_reason(name), last]))
        expect(problems, f"the decide step {messages}", (js["decide_status"], js["decide_messages"]), ("error", messages))
    return problems


@case("a-relative-settings-file-is-refused-before-any-read", "the_settings_file_path_rule_is_skipped")
def _():
    """The working folder holds a fix-test.json that names a folder with a stored result for the request, so a lookup with no path
    rule reads it and the entry reads approved, ok (#202). The case runs in that folder and goes back to the folder it came from."""
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    back = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "results").mkdir()
        (Path(tmp) / "results" / f"{KEY}.fix-{rid}.json").write_text(stored_text(a[0]), encoding="utf-8")
        (Path(tmp) / "fix-test.json").write_text(json.dumps({"result_dir": str(Path(tmp) / "results")}), encoding="utf-8")
        (Path(tmp) / f"{KEY}.approval.json").write_text(json.dumps(approval_doc([a])), encoding="utf-8")
        expect(problems, "the stored result that a lookup with no path rule reads", write_report.stored_result_of(Path(tmp) / "results", KEY, a[0]),
               (f"{KEY}.fix-{rid}.json", json.loads(stored_text(a[0])), None))
        config = copy.deepcopy(CONFIG)
        config["fix_test"]["settings_file"] = "fix-test.json"
        doc = {"mode": "fixes", "resume_url": URL, "run_key": KEY, "fix_tests": [],
               "decide": {"status": "ok", "continue": True, "messages": [], "decisions": [decision(rid, "invalid", [USED])], "approved": []}}
        os.chdir(tmp)
        try:
            out = write_report.run(doc, config, report_dir=tmp)
        finally:
            os.chdir(back)
        e = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))["entries"][0]
    expect(problems, "the entry", (e["outcome"], e["status"], e["reasons"][-1]),
           ("invalid", "error", "the result folder of the fix test could not be used: "
            "config.json fix_test.settings_file must be an absolute path, or start with ~"))
    return problems


@case("a-stored-ok-with-no-rows-is-an-error-entry", "the_stored_status_word_is_used_as_it_is")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    name = f"{KEY}.fix-{rid}.json"
    out, md, js = fixes([a], [decision(rid, "invalid", [USED])], [], stored={name: stored_text(a[0], variants=[], matching=[])})
    e = js["entries"][0]
    expect(problems, "the entry", (e["outcome"], e["status"], e["fix_test"]["status"], e["fix_test"]["continue"], e["fix_test"]["reasons"][-1]),
           ("approved", "error", "error", False, "the fix test said ok and gave no variants"))
    return problems


@case("a-wait-whose-approval-file-holds-another-link-writes-nothing", "the_link_of_the_wait_is_not_checked", "a_missing_link_is_not_refused")
def _():
    problems = []
    a = request("cpu_regression-test-server-1")
    rid = a[0]["request_id"]
    link = (f"this wait ended on the link {OTHER_URL!r}, and {KEY}.approval.json holds another link, so the approval file belongs to a later run "
            f"of the night and this run writes no fixes record")
    out, md, js = fixes([a], [decision(rid, "expired", ["no answer came"])], [], resume_url=OTHER_URL)
    expect(problems, "another link", (out["status"], out["continue"], out["messages"], md), ("precondition", False, [link], None))
    for label, given in (("no link", None), ("a blank link", "  "), ("a link that is not text", 5)):
        out, md, js = fixes([a], [decision(rid, "expired", ["no answer came"])], [], resume_url=given)
        expect(problems, label, (out["status"], out["continue"], out["messages"], md), ("precondition", False, ["resume_url is required"], None))
    out, md, js = fixes([a], [decision(rid, "expired", ["no answer came"])], [])
    expect(problems, "the link of the approval file", (out["status"], out["written"]), ("ok", True))
    return problems


PLANTS = {}


def plant(name, target, make):
    PLANTS[name] = (target, make)


def wrap(name, change):
    """A plant that calls the original and changes what it gave."""
    return lambda: (lambda *args, **kw: change(O[name](*args, **kw), *args))


def _quiet(out, *args):
    return dict(out, status="empty", reasons=[]) if out["ran"] else out


plant("a_missing_approvals_reads_as_no_fix_waits", "approvals_of",
      lambda: lambda v, k, f, *a: {"ran": True, "status": "empty", "reasons": [], "expires_at": None, "requests": [], "no_request": []} if v is None
      else O["approvals_of"](v, k, f, *a))
plant("a_missing_file_reads_as_no_request", "approvals_of",
      wrap("approvals_of", lambda out, *a: _quiet(out) if any("is not in the report folder" in r for r in out.get("reasons", [])) else out))
plant("an_unreadable_file_reads_as_ok", "approvals_of",
      wrap("approvals_of", lambda out, *a: _quiet(out) if any("cannot be read" in r for r in out.get("reasons", [])) else out))
plant("a_build_that_did_not_finish_reads_as_quiet", "approvals_of", wrap("approvals_of", lambda out, *a: _quiet(out) if out["status"] not in ("ok", "empty") else out))
plant("a_bad_no_request_reads_as_empty", "approvals_of",
      wrap("approvals_of", lambda out, *a: _quiet(out) if any("not a list of objects" in r for r in out.get("reasons", [])) else out))
plant("an_answer_that_is_not_an_object_reads_as_not_run", "approvals_of",
      lambda: lambda v, k, f, *a: {"ran": False} if v is not None and not isinstance(write_report.step_output(v), dict) else O["approvals_of"](v, k, f, *a))
plant("a_missing_status_reads_as_ok", "approvals_of",
      wrap("approvals_of", lambda out, *a: dict(out, status="ok", reasons=[]) if out.get("reasons") == ["the approval step gave no status"] else out))
plant("the_file_is_read_when_no_request_waits", "approvals_of",
      lambda: lambda v, k, f, *a: O["approvals_of"](dict(write_report.step_output(v), **{"continue": True, "status": "ok"})
                                                      if isinstance(write_report.step_output(v), dict) else v, k, f, *a))
plant("the_requests_are_not_read_from_the_file", "approvals_of", wrap("approvals_of", lambda out, *a: dict(out, requests=[])))
plant("the_reasons_by_finding_are_left_out", "approvals_of", wrap("approvals_of", lambda out, *a: dict(out, no_request=[])))
plant("a_status_word_is_left_out", "approvals_of",
      wrap("approvals_of", lambda out, *a: dict(out, no_request=[dict(n, status=None) for n in out["no_request"]]) if out["ran"] else out))
plant("the_sign_line_is_left_out", "render_approvals",
      wrap("render_approvals", lambda out, *a: [x for x in out if not x.startswith("python ")]))
plant("the_shows_text_is_not_fenced", "render_approvals",
      wrap("render_approvals", lambda out, *a: [x for x in out if not (len(x) >= 3 and set(x) == {"`"})]))


def _file_read_without_the_signer(key, folder):
    try:
        return json.loads((folder / f"{key}.approval.json").read_text(encoding="utf-8-sig")), []
    except (OSError, ValueError):
        return O["read_approval_file"](key, folder)


plant("a_file_the_signer_would_refuse_is_shown", "read_approval_file", lambda: _file_read_without_the_signer)


def _file_of_any_key(key, folder):
    document, why = O["read_approval_file"](key, folder)
    if why and why[0].endswith("is the file of another run key"):
        return json.loads((folder / f"{key}.approval.json").read_text(encoding="utf-8-sig")), []
    return document, why


plant("a_file_of_another_run_key_is_shown", "read_approval_file", lambda: _file_of_any_key)


def _unsupported_that_is_not_a_list_is_empty(inv, check_input, number_check):
    if isinstance(number_check, dict) and not isinstance(number_check.get("unsupported"), list):
        number_check = dict(number_check, unsupported=[])
    return O["verdict"](inv, check_input, number_check)


plant("a_non_list_unsupported_reads_as_an_empty_list", "verdict", lambda: _unsupported_that_is_not_a_list_is_empty)


def entry_plant(change):
    return wrap("entry_of", lambda out, *a: change(out))


plant("an_approved_request_with_no_result_reads_as_ok", "entry_of",
      entry_plant(lambda e: dict(e, status="ok") if "the request was approved and no fix test result was given" in e["reasons"] else e))
plant("a_request_with_no_decision_reads_as_expired", "entry_of",
      entry_plant(lambda e: dict(e, outcome="expired", status="ok", reasons=[]) if e["outcome"] == "no decision" else e))
plant("an_unknown_outcome_reads_as_expired", "entry_of",
      entry_plant(lambda e: dict(e, outcome="expired", status="ok", reasons=[]) if e["outcome"] == "unknown" else e))
plant("the_reasons_of_an_invalid_decision_are_left_out", "entry_of", entry_plant(lambda e: dict(e, reasons=[]) if e["outcome"] == "invalid" else e))
plant("a_rejected_request_loses_its_approver", "entry_of",
      entry_plant(lambda e: dict(e, approver=None, answered_at=None) if e["outcome"] == "rejected" else e))
plant("the_status_of_the_fix_test_is_dropped", "entry_of",
      entry_plant(lambda e: dict(e, status="ok") if e["outcome"] == "approved" and e["fix_test"] else e))
plant("a_result_for_an_unapproved_request_is_hidden", "entry_of",
      entry_plant(lambda e: dict(e, status="ok", fix_test=None, reasons=[]) if e["outcome"] != "approved" and e["fix_test"] else e))
plant("an_ok_with_no_variants_reads_as_no_match", "fix_test_of",
      lambda: lambda out: dict(O["fix_test_of"](out), status="ok", reasons=[]) if isinstance(out, dict) and out.get("status") == "ok" else O["fix_test_of"](out))
plant("the_harness_rows_are_left_out", "render_fixes",
      lambda: lambda r: O["render_fixes"](dict(r, entries=[dict(e, fix_test=dict(e["fix_test"], variants=[])) if e["fix_test"] else e
                                                            for e in r["entries"]])))
plant("the_decide_status_is_hidden", "analyse_fixes",
      lambda: lambda doc, key, folder, *a: dict(O["analyse_fixes"](doc, key, folder, *a), decide_status="ok", decide_messages=[]))

plant("the_refused_precondition_is_left_out_of_the_record", "analyse_fixes",
      lambda: lambda doc, key, folder, *a: {k: v for k, v in O["analyse_fixes"](doc, key, folder, *a).items() if k != "resume_refused_precondition"})
plant("the_refused_precondition_line_is_left_out_of_the_md", "render_fixes",
      lambda: lambda r: O["render_fixes"]({k: v for k, v in r.items() if k != "resume_refused_precondition"}))
plant("a_record_always_carries_a_refused_precondition", "analyse_fixes",
      lambda: lambda doc, key, folder, *a: dict(O["analyse_fixes"](doc, key, folder, *a), resume_refused_precondition=["x"]))
plant("a_refused_precondition_that_is_not_a_list_is_taken", "resume_refused_of",
      lambda: lambda decide: list(decide["resume_refused_precondition"]) if "resume_refused_precondition" in decide
      and not isinstance(decide["resume_refused_precondition"], dict) else None)


def _refused_of(change):
    """A resume_refused_of that cleans the list with `change` and not with clean_reasons."""
    def make():
        return lambda decide: change(decide["resume_refused_precondition"]) if "resume_refused_precondition" in decide else None
    return make


plant("the_refused_reasons_are_not_cleaned", "resume_refused_of", _refused_of(lambda given: [str(x)[:300] for x in given]))
plant("the_refused_reasons_are_not_cut", "resume_refused_of", _refused_of(lambda given: [write_report.one_line(x, 100000) for x in given]))
plant("the_refused_reasons_are_not_capped", "resume_refused_of", _refused_of(lambda given: [write_report.one_line(x, 300) for x in given]))


def _refused_line_for_an_empty_list(r):
    """The line with a colon and no bullet, in place of the sentence."""
    text = O["render_fixes"](r)
    if r.get("resume_refused_precondition") == []:
        text = text.replace(REFUSED_EMPTY_LINE, REFUSED_LINE)
    return text


def _refused_line_left_out_for_an_empty_list(r):
    """The report of the first #435 round: no line for an empty list."""
    text = O["render_fixes"](r)
    if r.get("resume_refused_precondition") == []:
        text = text.replace(REFUSED_EMPTY_LINE + "\n\n", "")
    return text


def _empty_list_sentence_in_the_first_section_only(r):
    """#445: the sentence for an empty list is written under the first request and left out under the others."""
    text = O["render_fixes"](r)
    if r.get("resume_refused_precondition") == []:
        first = text.index(REFUSED_EMPTY_LINE) + len(REFUSED_EMPTY_LINE)
        text = text[:first] + text[first:].replace(REFUSED_EMPTY_LINE + "\n\n", "")
    return text


plant("the_refused_line_is_written_for_an_empty_list", "render_fixes", lambda: _refused_line_for_an_empty_list)
plant("the_empty_list_sentence_is_written_only_in_the_first_section", "render_fixes", lambda: _empty_list_sentence_in_the_first_section_only)
plant("the_refused_line_is_left_out_for_an_empty_list", "render_fixes", lambda: _refused_line_left_out_for_an_empty_list)


def _clean_reasons_keeping_a_space_at_the_end(given, limit=300):
    """clean_reasons of the first #435 round: a cut can leave a space at the end of a line."""
    cleaned = [write_report.one_line(x, limit) for x in given]
    if len(cleaned) <= write_report.MAX_REASONS:
        return cleaned
    return cleaned[:write_report.MAX_REASONS - 1] + [f"and {len(cleaned) - write_report.MAX_REASONS + 1} more"]


plant("a_cut_that_ends_on_a_space_keeps_the_space", "clean_reasons", lambda: _clean_reasons_keeping_a_space_at_the_end)


def _decisions_taking_the_last(decide, ids):
    given = decide.get("decisions")
    if isinstance(given, list) and all(isinstance(d, dict) and isinstance(d.get("request_id"), str) for d in given):
        return {d["request_id"]: d for d in given if d["request_id"] in ids}, []
    return O["decisions_by_id"](decide, ids)


plant("two_decisions_for_a_request_are_taken_as_the_last", "decisions_by_id", lambda: _decisions_taking_the_last)
plant("a_decision_for_another_request_is_ignored", "decisions_by_id", lambda: _decisions_taking_the_last)


def _tests_taking_the_last(given, ids):
    if isinstance(given, list) and all(isinstance(t, dict) and isinstance(t.get("request_id"), str) and "fix_test" in t for t in given):
        return {t["request_id"]: write_report.step_output(t["fix_test"]) for t in given if t["request_id"] in ids}, []
    return O["fix_tests_by_id"](given, ids)


plant("two_fix_tests_for_a_request_are_taken_as_the_last", "fix_tests_by_id", lambda: _tests_taking_the_last)
plant("a_fix_test_for_another_request_is_ignored", "fix_tests_by_id", lambda: _tests_taking_the_last)
plant("an_output_for_another_request_is_accepted", "fix_tests_by_id",
      lambda: lambda given, ids: O["fix_tests_by_id"]([dict(t, fix_test=({k: v for k, v in write_report.step_output(t["fix_test"]).items() if k != "request_id"}
                                                                       if isinstance(write_report.step_output(t["fix_test"]), dict) else t["fix_test"]))
                                                       if isinstance(t, dict) and "fix_test" in t else t for t in given], ids)
      if isinstance(given, list) else O["fix_tests_by_id"](given, ids))
plant("a_missing_approval_file_is_ignored", "analyse_fixes",
      lambda: lambda doc, key, folder, *a: (O["analyse_fixes"](doc, key, folder, *a) if (folder / f"{key}.approval.json").exists()
                                        else {"mode": "fixes", "run_key": key, "run_at": None, "expires_at": None, "decide_status": "ok",
                                              "decide_messages": [], "entries": []}))
plant("an_unknown_mode_writes_the_report", "run",
      lambda: lambda doc, config, report_dir=None: O["run"]({k: v for k, v in doc.items() if k != "mode"} if doc.get("mode") not in ("fixes",) else doc,
                                                            config, report_dir))
plant("the_fixes_files_are_named_like_the_report", "fixes_paths",
      lambda: lambda key, config, report_dir=None: write_report.report_paths(key, config, report_dir))
plant("the_fixes_claim_is_the_claim_of_the_report", "fixes_paths",
      lambda: lambda key, config, report_dir=None: (lambda p: (p[0], p[1], p[2], p[0] / f"{key}.claim"))(O["fixes_paths"](key, config, report_dir)))
plant("the_outcomes_of_the_new_input_are_given_when_it_differs", "outcomes_of_disk", lambda: lambda disk: {})


plant("a_run_key_with_a_dot_is_accepted", "RUN_KEY", lambda: re.compile(r"[A-Za-z0-9._-]{1,80}"))


def _lone_file_replaced(key, what, folder, md_path, json_path, *rest):
    for p in (md_path, json_path):
        if p.exists() and not (md_path.exists() and json_path.exists()):
            p.unlink()
    return O["write_pair"](key, what, folder, md_path, json_path, *rest)


plant("a_lone_file_of_the_pair_is_replaced", "write_pair", lambda: _lone_file_replaced)


def _equal_lone_file_refused(key, what, folder, md_path, json_path, claim, md, js, *rest):
    for p, text in ((md_path, md), (json_path, js)):
        if p.exists() and not (md_path.exists() and json_path.exists()):
            p.write_text(text + "changed", encoding="utf-8")
    return O["write_pair"](key, what, folder, md_path, json_path, claim, md, js, *rest)


plant("a_lone_file_that_is_equal_is_refused", "write_pair", lambda: _equal_lone_file_refused)
plant("the_sign_line_names_the_reports_folder_under_the_repo_root", "sign_command_of",
      lambda: lambda key, config, report_dir=None: f"python components/approval-gate/sign_approval.py reports/{key}.approval.json")
plant("the_sign_line_names_the_folder_of_the_config_and_not_the_report_dir", "sign_command_of",
      lambda: lambda key, config, report_dir=None: O["sign_command_of"](key, config, None))
plant("the_sign_line_has_no_approver", "sign_command_of", wrap("sign_command_of", lambda line, *a: line.partition(" --approver")[0]))
plant("the_name_of_the_approver_is_not_in_double_quotes", "sign_command_of", wrap("sign_command_of", lambda line, *a: line.replace('"<name>"', "<name>")))


def _decide_that_did_not_finish_is_trusted(doc, key, folder, *a):
    decide = write_report.step_output(doc.get("decide"))
    if isinstance(decide, dict) and decide.get("status") not in ("ok", "empty"):
        out = O["analyse_fixes"](dict(doc, decide=dict(decide, status="ok")), key, folder, *a)
        return dict(out, decide_status=decide.get("status"))
    return O["analyse_fixes"](doc, key, folder, *a)


plant("an_approved_entry_stays_ok_when_the_decide_step_did_not_finish", "analyse_fixes", lambda: _decide_that_did_not_finish_is_trusted)
plant("an_empty_variants_list_is_kept_as_ok", "fix_test_of",
      lambda: lambda out: O["fix_test_of"](dict(out, variants=[ROW1]) if isinstance(out, dict) and out.get("variants") == [] else out))
plant("a_variants_list_with_a_non_object_is_kept_as_ok", "fix_test_of",
      lambda: lambda out: O["fix_test_of"](dict(out, variants=[v for v in out["variants"] if isinstance(v, dict)] or [ROW1])
                                           if isinstance(out, dict) and isinstance(out.get("variants"), list) else out))
plant("a_matching_name_with_no_variant_is_a_match", "fix_test_of",
      lambda: lambda out: (lambda kept: dict(kept, matching=out["matching"]) if isinstance(out, dict) and out.get("status") == "ok"
                           and isinstance(out.get("matching"), list) else kept)(O["fix_test_of"](dict(out, matching=[]) if isinstance(out, dict) else out)))
plant("a_continue_with_no_matching_name_is_counted", "render_fixes",
      lambda: lambda r: O["render_fixes"](dict(r, entries=[dict(e, fix_test=dict(e["fix_test"], matching=[2]))
                                                            if e["fix_test"] and e["fix_test"]["continue"] else e for e in r["entries"]])))
plant("a_non_text_approver_or_time_is_printed", "render_fixes",
      lambda: lambda r: O["render_fixes"](r) + ("\nAnswered by `x` at `None`.\n" if any(e["approver"] is not None and not isinstance(e["approver"], str)
                                                                                         or e["answered_at"] is not None and not isinstance(e["answered_at"], str)
                                                                                         for e in r["entries"]) else ""))


def _deep_file_stops_the_report(key, folder):
    """The read lets a RecursionError out: only a ValueError is caught around json.loads."""
    path = folder / f"{key}.approval.json"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return O["read_approval_file"](key, folder)
    try:
        json.loads(text)
    except ValueError:
        pass
    return O["read_approval_file"](key, folder)


def _deep_check_stops_the_report(key, folder):
    """The check lets a RecursionError out: the signer's file_problems is called with nothing around it."""
    path = folder / f"{key}.approval.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError:
        return O["read_approval_file"](key, folder)
    write_report.sign_approval.file_problems(document)
    return O["read_approval_file"](key, folder)


plant("a_file_nested_too_deep_stops_the_report", "read_approval_file", lambda: _deep_file_stops_the_report)
plant("a_check_that_is_too_deep_stops_the_report", "read_approval_file", lambda: _deep_check_stops_the_report)


def _lone_file_compared_without_run_at(key, what, folder, md_path, json_path, claim, md, js, *rest):
    """A lone file that differs from this run's text only by its run_at is taken as equal, and the missing file is written beside it."""
    have = [p for p in (md_path, json_path) if p.exists()]
    if len(have) == 1:
        lone = have[0]
        new = md if lone == md_path else js
        old = lone.read_text(encoding="utf-8")
        if lone == md_path:
            strip = lambda text: re.sub(r"Run at `[^`]*`\.\n\n", "", text)
            same = strip(old) == strip(new)
        else:
            drop = lambda text: {k: v for k, v in json.loads(text).items() if k != "run_at"}
            same = drop(old) == drop(new)
        if same:
            lone.write_text(new, encoding="utf-8")
    return O["write_pair"](key, what, folder, md_path, json_path, claim, md, js, *rest)


plant("a_lone_file_is_compared_without_its_run_at", "write_pair", lambda: _lone_file_compared_without_run_at)


def _lone_md_of_this_run_is_completed(key, what, folder, md_path, json_path, claim, md, js, *rest):
    """A lone md whose text is this run's md is taken as a write that was killed, and is written again with its json."""
    if md_path.exists() and not json_path.exists() and md_path.read_text(encoding="utf-8") == md:
        md_path.unlink()
    return O["write_pair"](key, what, folder, md_path, json_path, claim, md, js, *rest)


plant("a_lone_md_of_this_run_is_completed", "write_pair", lambda: _lone_md_of_this_run_is_completed)


def _md_written_before_the_json(key, what, folder, md_path, json_path, claim, md, js, *rest):
    """Nothing on disk: the md is written first. The files swap roles and texts, so the original writes the md in its first place."""
    if not md_path.exists() and not json_path.exists():
        return O["write_pair"](key, what, folder, json_path, md_path, claim, js, md, *rest)
    return O["write_pair"](key, what, folder, md_path, json_path, claim, md, js, *rest)


plant("the_md_is_written_before_the_json", "write_pair", lambda: _md_written_before_the_json)
plant("the_sign_line_is_cut_at_1000_characters", "render_approvals",
      wrap("render_approvals", lambda out, *a: [x[:1000] if x.startswith("python ") else x for x in out]))
plant("the_sign_line_is_compared_with_the_report", "same_report", lambda: lambda old_md, old_js, md, js: (old_md, old_js) == (md, js))
plant("an_ok_with_no_continue_reads_as_a_quiet_night", "approvals_of",
      lambda: lambda v, k, f, *a: O["approvals_of"](dict(write_report.step_output(v), **{"continue": True})
                                                      if isinstance(write_report.step_output(v), dict) and write_report.step_output(v).get("status") == "ok"
                                                      and write_report.step_output(v).get("continue") is not True else v, k, f, *a))
plant("the_sign_line_squeezes_spaces", "render_approvals",
      wrap("render_approvals", lambda out, *a: [" ".join(x.split()) if x.startswith("python ") else x for x in out]))
plant("an_incomplete_build_with_requests_reads_as_not_finished", "render_approvals",
      wrap("render_approvals", lambda out, *a: [x.replace("are incomplete", "did not finish") for x in out]))


plant("the_stored_result_is_not_read", "stored_results", lambda: lambda *a: {})
plant("a_stored_result_replaces_the_result_of_this_run", "analyse_fixes",
      lambda: lambda doc, key, folder, config=None: O["analyse_fixes"](dict(doc, fix_tests=[]), key, folder, config))


def _expired_read_as_invalid(doc, key, folder, config=None):
    decide = write_report.step_output(doc["decide"])
    changed = [dict(d, outcome="invalid") if d.get("outcome") == "expired" else d for d in decide["decisions"]]
    return O["analyse_fixes"](dict(doc, decide=dict(decide, decisions=changed)), key, folder, config)


plant("a_stored_result_is_read_for_a_request_that_was_not_invalid", "analyse_fixes", lambda: _expired_read_as_invalid)
plant("the_earlier_run_mark_is_left_out", "entry_of",
      entry_plant(lambda e: {k: v for k, v in dict(e, reasons=[r for r in e["reasons"] if "an earlier run of the night stored" not in r]).items()
                             if k != "earlier_run"}))
plant("an_unusable_stored_result_is_left_unsaid", "entry_of",
      entry_plant(lambda e: dict(e, status="precondition", reasons=[r for r in e["reasons"] if "stored fix test result" not in r and "result folder" not in r])
                  if e["outcome"] == "invalid" and any("stored fix test result" in r or "result folder" in r for r in e["reasons"]) else e))


def _another_request_is_read(folder, key, request):
    got = O["stored_result_of"](folder, key, request)
    if got and got[1] is None and "is not for this request" in got[2]:
        return got[0], json.loads((folder / got[0]).read_text(encoding="utf-8")), None
    return got


def _no_result_is_read_as_one(folder, key, request):
    got = O["stored_result_of"](folder, key, request)
    if got and got[1] is None and "holds no result" in got[2]:
        return got[0], {"status": "ok", "continue": True, "variants": [ROW1, ROW2], "matching": [2]}, None
    return got


plant("a_stored_result_of_another_request_is_read", "stored_result_of", lambda: _another_request_is_read)
plant("a_stored_file_that_holds_no_result_is_read_as_one", "stored_result_of", lambda: _no_result_is_read_as_one)


def _link_not_checked(doc, key, folder, *a):
    try:
        link = json.loads((folder / f"{key}.approval.json").read_text(encoding="utf-8"))["resume_url"]
    except (OSError, ValueError, KeyError):
        link = doc.get("resume_url")
    return O["analyse_fixes"](dict(doc, resume_url=link), key, folder, *a)


def _missing_link_is_not_refused(doc, key, folder, *a):
    given = doc.get("resume_url")
    if not isinstance(given, str) or not given.strip():
        doc = dict(doc, resume_url=json.loads((folder / f"{key}.approval.json").read_text(encoding="utf-8"))["resume_url"])
    return O["analyse_fixes"](doc, key, folder, *a)


plant("the_link_of_the_wait_is_not_checked", "analyse_fixes", lambda: _link_not_checked)
plant("a_missing_link_is_not_refused", "analyse_fixes", lambda: _missing_link_is_not_refused)


plant("the_answer_of_this_run_is_kept_on_a_stored_entry", "entry_of",
      wrap("entry_of", lambda out, *a: dict(out, approver=a[1].get("approver"), answered_at=a[1].get("answered_at")) if out.get("earlier_run") and a[1] else out))
plant("a_stored_failure_is_written_as_ok", "entry_of", entry_plant(lambda e: dict(e, status="ok") if e.get("earlier_run") else e))
plant("a_nan_in_a_stored_result_is_read", "refuse_constant", lambda: lambda name: float("nan"))
plant("an_unreadable_stored_file_reads_as_no_file", "stored_result_of",
      lambda: lambda folder, key, request: (lambda got: None if got and got[1] is None and "could not be read" in got[2] else got)(O["stored_result_of"](folder, key, request)))
plant("the_result_dir_is_read_as_written", "result_folder_of",
      lambda: lambda config: (Path(json.loads(Path(config["fix_test"]["settings_file"]).read_text(encoding="utf-8"))["result_dir"]), None))


def _wider_lookup(pick, unguarded_entry=False):
    """A plant for the guards of the lookup: `pick(decision, has_a_result_in_this_run)` says which more requests of the approval file are looked up."""
    def entry_of_that_takes_the_file(request, decision, tests, decide_messages, stored=None):
        e = O["entry_of"](request, decision, tests, decide_messages, stored)
        found = (stored or {}).get(request["request_id"])
        if found and found[1] is not None and request["request_id"] in tests:
            kept = dict(O["fix_test_of"](found[1]), already_done=True)
            e.update(outcome="approved", status=kept["status"], fix_test=kept, earlier_run=True, approver=None, answered_at=None,
                     reasons=e["reasons"] + [earlier_reason(found[0])])
        return e

    def make():
        def run(doc, key, folder, config=None):
            document, _ = O["read_approval_file"](key, folder)
            decided = {d["request_id"]: d for d in write_report.step_output(doc["decide"])["decisions"]}
            given = {t["request_id"] for t in doc.get("fix_tests") or []}

            def widened(key_, config_, requests):
                more = [r for r in document["requests"] if r not in requests and pick(decided.get(r["request_id"]), r["request_id"] in given)]
                return O["stored_results"](key_, config_, requests + more)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(write_report, "stored_results", widened))
                if unguarded_entry:
                    stack.enter_context(mock.patch.object(write_report, "entry_of", entry_of_that_takes_the_file))
                return O["analyse_fixes"](doc, key, folder, config)
        return run
    return make


plant("an_invalid_request_with_a_result_in_this_run_reads_the_stored_file", "analyse_fixes",
      _wider_lookup(lambda d, given: d is not None and d.get("outcome") == "invalid" and given, unguarded_entry=True))
plant("a_stored_result_is_read_for_a_request_with_no_decision", "analyse_fixes", _wider_lookup(lambda d, given: d is None))


def _stored_entry_trusted(doc, key, folder, config=None):
    out = O["analyse_fixes"](doc, key, folder, config)
    return dict(out, entries=[dict(e, status=e["fix_test"]["status"], reasons=e["reasons"][:2]) if e.get("earlier_run") else e for e in out["entries"]])


plant("a_stored_entry_is_trusted_when_the_decide_step_did_not_finish", "analyse_fixes", lambda: _stored_entry_trusted)


def _path_rule_skipped(config):
    """The lookup reads the settings file with no path rule, so a relative name is read against the working folder (#197 item 1)."""
    with mock.patch.object(approval_decide, "settings_file_problems", lambda text: []):
        return O["result_folder_of"](config)


def _stored_status_word_as_it_is(request, decision, tests, decide_messages, stored=None):
    """A stored entry takes the status word of the file, and not the status after the checks of fix_test_of (#197 item 2)."""
    e = O["entry_of"](request, decision, tests, decide_messages, stored)
    if e.get("earlier_run"):
        e["status"] = stored[request["request_id"]][1]["status"]
    return e


plant("the_settings_file_path_rule_is_skipped", "result_folder_of", lambda: _path_rule_skipped)
plant("the_stored_status_word_is_used_as_it_is", "entry_of", lambda: _stored_status_word_as_it_is)

# #411: the sentence under the counts says a fix test ran only when one gave ok.
RAN_SENTENCE = "The fix test ran each approved variant on the copy only. This report applies nothing to any database."
NONE_RAN_SENTENCE = "No fix test ran a variant. This report applies nothing to any database."


def some_ran_sentence(n, m):
    return f"The fix test ran the variants of {n} of {m} approved requests on the copy only. This report applies nothing to any database."


def _sentence_always_says_ran(r):
    return O["render_fixes"](r).replace(NONE_RAN_SENTENCE, RAN_SENTENCE)


def _sentence_says_ran_for_any_fix_test(r):
    text = O["render_fixes"](r)
    return text.replace(NONE_RAN_SENTENCE, RAN_SENTENCE) if any(e["fix_test"] for e in r["entries"]) else text


def _sentence_says_ran_for_any_approval(r):
    text = O["render_fixes"](r)
    return text.replace(NONE_RAN_SENTENCE, RAN_SENTENCE) if any(e["outcome"] == "approved" for e in r["entries"]) else text


def _sentence_looks_only_at_the_first_entry(r):
    first = r["entries"][0]["fix_test"] if r["entries"] else None
    text = O["render_fixes"](r)
    return text if first and first["status"] == "ok" else text.replace(RAN_SENTENCE, NONE_RAN_SENTENCE)


def _sentence_says_each_when_only_some_ran(r):
    text = O["render_fixes"](r)
    approved = sum(1 for e in r["entries"] if e["outcome"] == "approved")
    for n in range(approved):
        text = text.replace(some_ran_sentence(n, approved), RAN_SENTENCE)
    return text


def _sentence_counts_every_fix_test_as_one_that_ran(r):
    text = O["render_fixes"](r)
    approved = sum(1 for e in r["entries"] if e["outcome"] == "approved")
    gave = sum(1 for e in r["entries"] if e["fix_test"])
    for n in range(approved):
        text = text.replace(some_ran_sentence(n, approved), some_ran_sentence(gave, approved))
    return text


def _sentence_without_the_nothing_applied_half(r):
    return O["render_fixes"](r).replace(" This report applies nothing to any database.", "")


def _sentence_says_each_when_nothing_was_approved(r):
    """The report before #423: any ok fix test result counts as a run, so with 0 approved requests the sentence says each."""
    text = O["render_fixes"](r)
    if not any(e["outcome"] == "approved" for e in r["entries"]) and any(e["fix_test"] and e["fix_test"]["status"] == "ok" for e in r["entries"]):
        text = text.replace(NONE_RAN_SENTENCE, RAN_SENTENCE)
    return text


def _sentence_counts_when_no_approved_request_ran(r):
    """The report before round 2 of #435: `ran` is true for any ok result of an approved or rejected request, so one approved request whose
    fix test gave error beside a rejected request with an ok result gives "0 of 1" and not "No fix test ran a variant."."""
    text = O["render_fixes"](r)
    approved = sum(1 for e in r["entries"] if e["outcome"] == "approved")
    ran_n = sum(1 for e in r["entries"] if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["status"] == "ok")
    if approved > 0 and ran_n == 0 and any(e["fix_test"] and e["fix_test"]["status"] == "ok" for e in r["entries"]):
        text = text.replace(NONE_RAN_SENTENCE, some_ran_sentence(0, approved))
    return text


def _count_of_matches_for_every_request(r):
    """The count before round 2 of #435: a fix test result of a request that was not approved counts too."""
    text = O["render_fixes"](r)
    real = sum(1 for e in r["entries"] if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["continue"] and e["fix_test"]["matching"])
    every = sum(1 for e in r["entries"] if e["fix_test"] and e["fix_test"]["continue"] and e["fix_test"]["matching"])
    return text.replace(MATCHED.format(real), MATCHED.format(every))


def _count_without_the_stored_results(r):
    """#445: a result that an earlier run stored (`earlier_run`) is left out of the count of matches."""
    text = O["render_fixes"](r)
    real = sum(1 for e in r["entries"] if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["continue"] and e["fix_test"]["matching"])
    kept = sum(1 for e in r["entries"] if e["outcome"] == "approved" and not e.get("earlier_run") and e["fix_test"] and e["fix_test"]["continue"]
               and e["fix_test"]["matching"])
    return text.replace(MATCHED.format(real), MATCHED.format(kept))


def _run_now_for_a_request_that_was_not_approved(r):
    """#445: the section of a request that was not approved says `run now` for a result that was given for it."""
    return O["render_fixes"](r).replace(NOT_APPROVED_WORDS, "run now.")


def _sections_changed(r, change):
    """The Markdown of render_fixes with `change(entry, the text of its section)` applied to each request section (they come in the order of the entries)."""
    head, *sections = O["render_fixes"](r).split("\n### ")
    assert len(sections) == len(r["entries"])
    return "\n### ".join([head] + [change(e, s) for e, s in zip(r["entries"], sections)])


def _run_now_for_an_expired_or_invalid_request(r):
    """#467: the words for a result given for a request that was not approved are written for a rejected request only."""
    return _sections_changed(r, lambda e, s: s.replace(NOT_APPROVED_WORDS, "run now.") if e["outcome"] in ("expired", "invalid") else s)


def _stored_earlier_for_a_rejected_request(r):
    """#467: already_done is read before the outcome."""
    return _sections_changed(r, lambda e, s: s.replace(NOT_APPROVED_WORDS, "a result that was stored earlier.")
                             if e["outcome"] == "rejected" and e["fix_test"] and e["fix_test"]["already_done"] else s)


def _not_approved_for_an_approved_request_with_an_error(r):
    """#467: the entry status is read in place of the outcome."""
    return _sections_changed(r, lambda e, s: s.replace("run now.", NOT_APPROVED_WORDS) if e["outcome"] == "approved" and e["status"] != "ok" else s)


def _without_the_fix_test_part_for_an_expired_request(r):
    """Field-2's probe W1 on PR 580: the section of an expired request ends before its fix test line."""
    return _sections_changed(r, lambda e, s: s[:s.index("Fix test:")] if e["outcome"] == "expired" else s)


def _without_the_match_line_for_an_expired_request(r):
    """Field-2's probe W2 on PR 580: the section of an expired request has no match line."""
    return _sections_changed(r, lambda e, s: "\n".join(x for x in s.split("\n") if not x.startswith("Variants with the same rows"))
                             if e["outcome"] == "expired" else s)


def _run_now_for_a_request_that_is_not_rejected_expired_or_invalid(r):
    """Field-2's probe W3 on PR 580: the words for a result given for a request that was not approved are written for rejected, expired and invalid only."""
    return _sections_changed(r, lambda e, s: s.replace(NOT_APPROVED_WORDS, "run now.") if e["outcome"] in ("waiting", "no decision", "unknown") else s)


def _without_the_rows_for_a_request_that_was_not_approved(r):
    """Field-2's probe W4 on PR 580: the rows under `Rows of the harness:` are left out for a request that was not approved."""
    return _sections_changed(r, lambda e, s: re.sub(r"Rows of the harness:\n\n(`{3,})\n.*?\n\1\n\n", "", s, flags=re.S) if e["outcome"] != "approved" else s)


def _run_now_for_a_stored_result_of_an_approved_request(r):
    """Field-2's plant S1 on PR 580: an approved request with a stored result says `run now.`"""
    return _sections_changed(r, lambda e, s: s.replace("a result that was stored earlier.", "run now.")
                             if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["already_done"] else s)


plant("a_result_for_an_expired_or_invalid_request_says_run_now", "render_fixes", lambda: _run_now_for_an_expired_or_invalid_request)
plant("a_fix_test_part_is_left_out_for_an_expired_request", "render_fixes", lambda: _without_the_fix_test_part_for_an_expired_request)
plant("a_match_line_is_left_out_for_an_expired_request", "render_fixes", lambda: _without_the_match_line_for_an_expired_request)
plant("the_new_words_are_written_for_rejected_expired_and_invalid_only", "render_fixes", lambda: _run_now_for_a_request_that_is_not_rejected_expired_or_invalid)
plant("the_harness_rows_are_left_out_for_a_request_that_was_not_approved", "render_fixes", lambda: _without_the_rows_for_a_request_that_was_not_approved)
plant("a_stored_result_of_an_approved_request_says_run_now", "render_fixes", lambda: _run_now_for_a_stored_result_of_an_approved_request)
plant("a_stored_result_for_a_rejected_request_says_it_was_stored_earlier", "render_fixes", lambda: _stored_earlier_for_a_rejected_request)
plant("an_approved_request_whose_fix_test_gave_error_says_it_was_not_approved", "render_fixes", lambda: _not_approved_for_an_approved_request_with_an_error)
plant("a_result_for_a_request_that_was_not_approved_is_counted_as_a_match", "render_fixes", lambda: _count_of_matches_for_every_request)
plant("a_stored_result_is_left_out_of_the_count", "render_fixes", lambda: _count_without_the_stored_results)
plant("a_result_for_a_request_that_was_not_approved_says_run_now", "render_fixes", lambda: _run_now_for_a_request_that_was_not_approved)
plant("each_is_written_when_nothing_was_approved", "render_fixes", lambda: _sentence_says_each_when_nothing_was_approved)
plant("the_count_is_written_when_no_approved_request_ran", "render_fixes", lambda: _sentence_counts_when_no_approved_request_ran)
plant("the_old_sentence_is_always_written", "render_fixes", lambda: _sentence_always_says_ran)
plant("any_fix_test_counts_as_a_run", "render_fixes", lambda: _sentence_says_ran_for_any_fix_test)
plant("an_approval_counts_as_a_run", "render_fixes", lambda: _sentence_says_ran_for_any_approval)
plant("only_the_first_entry_is_looked_at", "render_fixes", lambda: _sentence_looks_only_at_the_first_entry)
plant("the_nothing_applied_half_is_left_out", "render_fixes", lambda: _sentence_without_the_nothing_applied_half)
plant("each_is_written_when_only_some_requests_ran", "render_fixes", lambda: _sentence_says_each_when_only_some_ran)
plant("every_fix_test_result_counts_as_one_that_ran", "render_fixes", lambda: _sentence_counts_every_fix_test_as_one_that_ran)


def sentence_of(reqs, decisions, fix_tests):
    out, md, js = fixes(reqs, decisions, fix_tests)
    return out["status"], [line for line in md.split("\n") if line.endswith("applies nothing to any database.")]


@case("the-fixes-report-says-a-fix-test-ran-only-when-one-gave-ok", "the_old_sentence_is_always_written", "any_fix_test_counts_as_a_run",
      "an_approval_counts_as_a_run", "only_the_first_entry_is_looked_at", "the_nothing_applied_half_is_left_out",
      "each_is_written_when_only_some_requests_ran", "every_fix_test_result_counts_as_one_that_ran",
      "each_is_written_when_nothing_was_approved", "the_count_is_written_when_no_approved_request_ran",
      "a_result_for_a_request_that_was_not_approved_is_counted_as_a_match")
def _():
    problems = []
    reqs = [request(f"cpu_regression-test-server-{n}", sql=f"SELECT {n} AS x;") for n in range(1, 3)]
    a, b = [r["request_id"] for r, _ in reqs]
    approved = [decision(a, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z"),
                decision(b, "approved", approver="tester", answered_at="2026-01-15T07:01:00.000000Z")]
    precondition = {"status": "precondition", "continue": False, "reasons": ["the openssl command was not found on PATH"], "run_key": KEY}
    ok_a = {"request_id": a, "fix_test": fix_test_output(a)}
    ok_b = {"request_id": b, "fix_test": fix_test_output(b)}
    for label, decisions, tests, want in (
            ("one fix test ok and a second approved request with no result", approved, [ok_a], some_ran_sentence(1, 2)),
            ("one approved request and its fix test ok", approved[:1], [ok_a], RAN_SENTENCE),
            ("two approved requests and both fix tests ok", approved, [ok_a, ok_b], RAN_SENTENCE),
            ("the first rejected and the second approved with its fix test ok", [decision(a, "rejected"), approved[1]], [ok_b], RAN_SENTENCE),
            ("the only fix test gave precondition", approved, [{"request_id": a, "fix_test": dict(precondition, request_id=a)}], NONE_RAN_SENTENCE),
            ("approved and no fix test result", approved[:1], [], NONE_RAN_SENTENCE),
            ("nothing approved", [decision(a, "rejected"), decision(b, "expired")], [], NONE_RAN_SENTENCE),
            ("the first gave precondition and the second ok", approved,
             [{"request_id": a, "fix_test": dict(precondition, request_id=a)}, ok_b], some_ran_sentence(1, 2)),
            ("the first ok and the second gave precondition", approved, [ok_a, {"request_id": b, "fix_test": dict(precondition, request_id=b)}],
             some_ran_sentence(1, 2)),
            ("an ok with no variants is an error", approved[:1], [{"request_id": a, "fix_test": fix_test_output(a, variants=[])}],
             NONE_RAN_SENTENCE),
            # #423: nothing approved, and an ok result for the rejected one, which is an error entry
            ("nothing approved and an ok result for the rejected request", [decision(a, "rejected"), decision(b, "expired")], [ok_a],
             NONE_RAN_SENTENCE),
            ("nothing approved and an ok result for each of two rejected requests", [decision(a, "rejected"), decision(b, "rejected")],
             [ok_a, ok_b], NONE_RAN_SENTENCE),
            # one approved request whose fix test gave error (an ok with no variants), and a rejected request with an ok result
            ("an approved request whose fix test gave error and a rejected request with an ok result",
             [approved[0], decision(b, "rejected")], [{"request_id": a, "fix_test": fix_test_output(a, variants=[])}, ok_b],
             NONE_RAN_SENTENCE)):
        expect(problems, label, sentence_of(reqs, decisions, tests), ("ok", [want]))
    # the count above the sentence counts approved requests only, as the sentence does (field-1, round 1 of #435)
    for label, decisions, tests, count in (
            ("nothing approved and an ok result for a rejected request", [decision(a, "rejected"), decision(b, "expired")], [ok_a], 0),
            ("one approved ok and one rejected ok", [approved[0], decision(b, "rejected")], [ok_a, ok_b], 1),
            ("two approved ok", approved, [ok_a, ok_b], 2)):
        _, md, _ = fixes(reqs, decisions, tests)
        expect(problems, f"{label}: the count", [x for x in md.split("\n") if x.startswith("- Fix tests with at least one")],
               [MATCHED.format(count)])
    return problems


class Fixes(unittest.TestCase):
    def test_every_planted_defect_is_named_by_a_case_and_every_name_is_a_plant(self):
        named = {p for _, plants, _ in CASES for p in plants}
        self.assertEqual(sorted(named), sorted(PLANTS))

    def test_every_case_has_its_own_name(self):
        names = [name for name, _, _ in CASES]
        self.assertEqual(len(names), len(set(names)))

    def test_each_case_passes_on_the_unchanged_code(self):
        for name, _, fn in CASES:
            with self.subTest(case=name):
                self.assertEqual(fn(), [])

    def test_each_case_fails_while_a_defect_that_it_names_is_planted(self):
        for name, plants, fn in CASES:
            for p in plants:
                target, make = PLANTS[p]
                with self.subTest(case=name, defect=p), mock.patch.object(write_report, target, make()):
                    try:
                        found = fn()
                    except Exception as e:  # a plant may break the case by crashing it, and that is a failure too
                        found = [f"crashed: {e.__class__.__name__}"]
                    self.assertNotEqual(found, [], f"the planted defect {p!r} passed the case {name!r}")


class FixesJsonWithALoneSurrogate(unittest.TestCase):
    """#377: the json of the fixes report goes through dump_json, so a lone surrogate in a result is written exact as an escape."""

    def test_a_lone_surrogate_in_an_error_message_of_a_fix_test_is_written_exact(self):
        reqs = [request("cpu_regression-test-server-1")]
        rid = reqs[0][0]["request_id"]
        ft = dict(fix_test_output(rid), variants=[ROW1, dict(ROW2, error_message="a\ud800b")])
        out, md, js = fixes(reqs, [decision(rid, "approved", approver="tester", answered_at="2026-01-15T07:00:00.000000Z")],
                            [{"request_id": rid, "fix_test": ft}])
        self.assertEqual(out["status"], "ok", out)
        self.assertIn("a\ud800b", json.dumps(js, ensure_ascii=False))


class FixesMdWithALoneSurrogate(unittest.TestCase):
    """#389: the md of the fixes report goes through no_lone_surrogate, so a lone surrogate in it does not fail the write as UTF-8."""

    def test_run_fixes_writes_both_files_when_its_md_text_holds_a_lone_surrogate(self):
        # No input reaches the md of the fixes report unscrubbed today, so render_fixes is made to give one.
        reqs = [request("cpu_regression-test-server-1")]
        rid = reqs[0][0]["request_id"]
        real = write_report.render_fixes
        with mock.patch.object(write_report, "render_fixes", lambda r: real(r) + "\udc00"):
            out, md, js = fixes(reqs, [decision(rid, "rejected")], [])
        self.assertEqual(out["status"], "ok", out)
        self.assertTrue(md.endswith("\ufffd"), ascii(md[-20:]))


class FixesMdPlants(unittest.TestCase):
    """#389: planted defects of the call in run_fixes. Each one replaces the helper, and the case above must fail."""
    CASE = "test_run_fixes_writes_both_files_when_its_md_text_holds_a_lone_surrogate"

    PLANTS = [
        ("the md of the fixes report is not scrubbed", lambda md: md),
        ("the helper replaces only D800 to DBFF", lambda md: "".join("\ufffd" if "\ud800" <= c <= "\udbff" else c for c in md)),
        ("the helper drops the surrogate", lambda md: "".join(c for c in md if not "\ud800" <= c <= "\udfff")),
    ]

    @staticmethod
    def passes():
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromName(FixesMdPlants.CASE, FixesMdWithALoneSurrogate).run(result)
        return result.wasSuccessful()

    def test_the_case_passes_without_a_defect(self):
        self.assertTrue(self.passes())

    def test_each_planted_defect_fails_the_case(self):
        for description, replacement in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(write_report, "no_lone_surrogate", replacement):
                self.assertFalse(self.passes(), f"the planted defect {description!r} passed the case {self.CASE!r}")


if __name__ == "__main__":
    unittest.main()
