"""Test of build_approvals.py: each rule of `prepare` and `build` has a case, and each case has a planted defect that it must catch.

    python engines/morning-check/tests/test_build_approvals.py

The cases write only to a temporary folder and read a settings file with test values only. The planted defects are copies
of build_approvals.py with one line changed. Each must fail the case that names it, and the unchanged code must pass it.
"""
import copy
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import mc_common  # noqa: E402

GATE = cb.MC.parents[1] / "components" / "approval-gate"
sys.path.insert(0, str(GATE))
import approval_gate  # noqa: E402
import sign_approval  # noqa: E402

SOURCE = cb.MC / "build_approvals.py"
CONFIG = mc_common.load_config()
KEY = "2026-01-15T06Z"
URL = "http://127.0.0.1:5678/webhook-waiting/1234"
NOW = "2026-01-15T07:00:00Z"
# Issue 364 and 382: the case of the clock at the call runs with NOW, before the host clock, and with the same moment after it. A
# build that takes the earlier of a read at import and a read at the call passes on the side before the host clock, as the
# earlier of the two is the moment itself. One that takes the later passes on the side after it. The moment is shifted by a span
# of whole days worked out from the host clock, so it lands about 10 years ahead of it and has no end date.
AFTER_HOST_NOW = (date.fromisoformat(NOW[:10]) + timedelta(days=(datetime.now(timezone.utc).date() - date.fromisoformat(NOW[:10])).days + 3652)
                  ).isoformat() + NOW[10:]
SQL = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"
FIX = {"what": "Read through an index.", "why": "It filters on OwnerUserId.", "how_to_test": "Compare the rows on a copy."}
WINDOW = {"start": "2026-01-14T18:00:00Z", "end": "2026-01-15T06:00:00Z"}
SETTINGS = {"server": "test-instance", "database": "CopyDb", "copy_of": "SourceDb", "approver_key_owner": "test.approver"}
NOT_REGRESSION = "the finding is not a CPU regression, so its fix stays as words"
NO_FIX = "the investigation proposed no fix with what, why and how_to_test"
CUT_PAGE = "the page was cut or not known to be whole, so the query to test is not known"
NO_COST_ROW = "the page holds no cost regression, so no fix can be tested"
NO_REASON = "the regression rows do not say why they are listed (no regression_reason), so no fix can be tested"


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Env:
    """A temporary folder with a settings file, and the config that points at it."""

    def __init__(self, settings=SETTINGS):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings_path = self.dir / "fix-test.json"
        if settings is not None:
            self.settings_path.write_text(json.dumps(settings), encoding="utf-8")
        self.config = copy.deepcopy(CONFIG)
        self.config["fix_test"]["settings_file"] = str(self.settings_path)
        self.reports = self.dir / "reports"
        # So that no case reads or moves a file in engines/morning-check/reports (#57).
        self.config["report_dir"] = str(self.reports)

    def close(self):
        self._tmp.cleanup()


def row(**more):
    return {**{"database_name": "SourceDb", "query_id": 7, "query_text": SQL, "query_text_truncated": False,
               "regression_reason": "cost"}, **more}


def finding(fid="cpu_regression-test-server-1", kind="cpu_regression", rows=None, **more):
    return {**{"id": fid, "kind": kind, "server": "test-server-1", "data": {"regressions": [row()] if rows is None else rows},
               "slice_truncated": False}, **more}


def inv_entry(fid="cpu_regression-test-server-1", fix=FIX, truncated=False, number_check="ok", **more):
    inv = {"status": "ok", "continue": True, "tool_data_truncated": truncated,
           "result": {"summary": "The query used more CPU.", "evidence": [{"tool": "t", "field": "f", "value": "SELECT 1"}]}}
    if fix is not None:
        inv["result"]["proposed_fix"] = fix
    nc = {"status": "ok", "continue": True} if number_check == "ok" else number_check
    return {**{"finding_id": fid, "investigation": inv, "check_input": {"status": "ok", "continue": True}, "number_check": nc}, **more}


def prepare_input(findings=None, invs=None, key=KEY):
    findings = [finding()] if findings is None else findings
    invs = [inv_entry(f["id"]) for f in findings] if invs is None else invs
    return {"build": {"findings": findings, "window": WINDOW}, "investigations": invs, "run_key": key}


def reasons_of(mod, env, **kw):
    out = mod.prepare(prepare_input(**kw), env.config)
    return out["no_request"], out


def one_reason(mod, env, expected, status="empty", **kw):
    skipped, out = reasons_of(mod, env, **kw)
    assert skipped == [{"finding_id": "cpu_regression-test-server-1", "reason": expected}], skipped
    assert out["variants_inputs"] == [] and out["status"] == status and out["continue"] is False, out


# ---- prepare ----

def case_prepare_gives_an_input_only_for_a_cpu_regression(mod, env):
    fs = [finding("deadlock-a", "deadlock"), finding("blocking-a", "blocking"), finding("cpu_regression-test-server-1")]
    out = mod.prepare(prepare_input(fs), env.config)
    assert out["status"] == "ok" and out["continue"] is True, out
    assert out["variants_inputs"] == [{"finding_id": "cpu_regression-test-server-1", "database": "SourceDb", "original_sql": SQL,
                                       "proposed_fix": FIX}], out["variants_inputs"]
    assert out["sources"] == {"cpu_regression-test-server-1": {"server": "test-server-1", "database": "SourceDb", "query_id": 7}}
    assert out["no_request"] == [{"finding_id": "deadlock-a", "reason": NOT_REGRESSION},
                                 {"finding_id": "blocking-a", "reason": NOT_REGRESSION}], out["no_request"]


def case_the_original_text_is_the_text_of_lite_never_the_investigation(mod, env):
    entry = inv_entry()
    entry["investigation"]["result"]["summary"] = "The agent quotes SELECT 1 FROM dbo.Other"
    entry["investigation"]["result"]["evidence"] = [{"tool": "t", "field": "query_text", "value": "SELECT 2 FROM dbo.Other"}]
    out = mod.prepare(prepare_input(invs=[entry]), env.config)
    assert out["variants_inputs"][0]["original_sql"] == SQL, out["variants_inputs"]


def case_a_fix_with_a_word_missing_gets_no_request(mod, env):
    for word in ("what", "why", "how_to_test"):
        fix = {k: v for k, v in FIX.items() if k != word}
        one_reason(mod, env, NO_FIX, invs=[inv_entry(fix=fix)])
    one_reason(mod, env, NO_FIX, invs=[inv_entry(fix={**FIX, "why": "  "})])
    one_reason(mod, env, NO_FIX, invs=[inv_entry(fix=None)])


def case_an_investigation_with_no_write_up_gets_no_request(mod, env):
    entry = inv_entry()
    entry["investigation"] = {**entry["investigation"], "status": "unavailable", "continue": False, "messages": ["failed"]}
    # An investigation that could not run gives its word to the status (#57). A missing one is a quiet night.
    one_reason(mod, env, "the investigation gave no write-up", status="unavailable", invs=[entry])
    one_reason(mod, env, "the investigation gave no write-up", invs=[])
    # Only the word true is a go: 1 and "true" are not.
    for odd in (1, "true"):
        entry = inv_entry()
        entry["investigation"]["continue"] = odd
        one_reason(mod, env, "the investigation gave no write-up", invs=[entry])


def case_a_number_check_that_did_not_pass_gets_no_request(mod, env):
    one_reason(mod, env, "the number check did not pass: status ok, continue false",
               invs=[inv_entry(number_check={"status": "ok", "continue": False})])
    # A check that could not run (error, precondition, unavailable, not_collected) is not a quiet night: its word is the status.
    for word in ("error", "precondition", "unavailable", "not_collected"):
        one_reason(mod, env, f"the number check did not pass: status {word}, continue true", status=word,
                   invs=[inv_entry(number_check={"status": word, "continue": True})])
    one_reason(mod, env, "the number check did not pass: status error, continue false", status="error",
               invs=[inv_entry(number_check={"status": "error", "continue": False})])
    one_reason(mod, env, "the number check did not run", invs=[inv_entry(number_check=None)])
    # Only the word true is a go: 1 and "true" are not.
    one_reason(mod, env, "the number check did not pass: status ok, continue 1",
               invs=[inv_entry(number_check={"status": "ok", "continue": 1})])
    one_reason(mod, env, 'the number check did not pass: status ok, continue "true"',
               invs=[inv_entry(number_check={"status": "ok", "continue": "true"})])


def case_a_number_check_with_an_unsupported_number_gets_no_request(mod, env):
    reason = "the number check found numbers that are not in the data"
    unsupported = [{"number": "5", "context": "five"}]
    one_reason(mod, env, reason, invs=[inv_entry(number_check={"status": "ok", "continue": True, "unsupported": unsupported})])
    # An empty list, or no key, is a pass. A value that is no list is not an empty list: it gets no request either (#56).
    out = mod.prepare(prepare_input(invs=[inv_entry(number_check={"status": "ok", "continue": True, "unsupported": []})]), env.config)
    assert out["status"] == "ok", out
    out = mod.prepare(prepare_input(invs=[inv_entry(number_check={"status": "ok", "continue": True})]), env.config)
    assert out["status"] == "ok", out
    for value in ("yes", True, 5, {"number": "5"}, {}, "", 0, False):
        one_reason(mod, env, reason, invs=[inv_entry(number_check={"status": "ok", "continue": True, "unsupported": value})])


def case_cut_data_gets_no_request(mod, env):
    cut = "the data of the investigation was cut, so its numbers are not verified"
    one_reason(mod, env, cut, invs=[inv_entry(truncated=True)])
    entry = inv_entry()
    del entry["investigation"]["tool_data_truncated"]
    one_reason(mod, env, cut, invs=[entry])


def case_a_page_with_no_row_or_several_rows_gets_no_request(mod, env):
    one_reason(mod, env, "the finding's data holds no regression row", findings=[finding(rows=[])])
    # Two cost rows: the query to test is not known, cut or not, and the count is the count of cost rows (#340).
    ambiguous = "the page holds 2 cost regressions and the fix does not name one, so the query to test is not known"
    one_reason(mod, env, ambiguous, findings=[finding(rows=[row(), row(query_id=8)])])
    one_reason(mod, env, ambiguous, findings=[finding(rows=[row(), row(query_id=8)], slice_truncated=True)])
    # A row that is not a cost row does not count: the count says 2 of 3 rows.
    one_reason(mod, env, ambiguous, findings=[finding(rows=[row(), row(query_id=8, regression_reason="errors"), row(query_id=9)])])
    # cost,errors is a cost row, so it counts as the second one.
    one_reason(mod, env, ambiguous, findings=[finding(rows=[row(), row(query_id=8, regression_reason="cost,errors")])])
    one_reason(mod, env, "the page holds 3 cost regressions and the fix does not name one, so the query to test is not known",
               findings=[finding(rows=[row(), row(query_id=8), row(query_id=9)])])


def case_a_page_whose_rows_say_no_reason_gets_its_own_reason(mod, env):
    # A Lite that writes no regression_reason lists no reason, so "no cost regression" would not be true of its page (#340).
    nameless = row()
    del nameless["regression_reason"]
    one_reason(mod, env, NO_REASON, findings=[finding(rows=[nameless])])
    one_reason(mod, env, NO_REASON, findings=[finding(rows=[nameless, {**nameless, "query_id": 8}])])
    # Rows that are no objects say nothing either.
    for item in ("cost", None, 5, ["cost"]):
        one_reason(mod, env, NO_REASON, findings=[finding(rows=[item])])
    # A cut page gets the cut reason first, as with a page that has a reason.
    one_reason(mod, env, CUT_PAGE, findings=[finding(rows=[nameless], slice_truncated=True)])


COST_SQL = "SELECT c.Id FROM dbo.Comments AS c WHERE c.UserId = 22656"


def case_a_cost_row_beside_other_rows_is_the_one_that_gets_the_request(mod, env):
    # An errors row has no cost comparison, so the cost row is the one query to test. Each order of the page gives the same request.
    errors = row(query_id=7, query_text=SQL, regression_reason="errors")
    cost = row(query_id=8, query_text=COST_SQL, regression_reason="cost")
    for rows in ([errors, cost], [cost, errors]):
        out = mod.prepare(prepare_input([finding(rows=rows)]), env.config)
        assert out["status"] == "ok" and out["continue"] is True and out["no_request"] == [], out
        assert out["variants_inputs"] == [{"finding_id": "cpu_regression-test-server-1", "database": "SourceDb", "original_sql": COST_SQL,
                                           "proposed_fix": FIX}], out["variants_inputs"]
        assert out["sources"] == {"cpu_regression-test-server-1": {"server": "test-server-1", "database": "SourceDb", "query_id": 8}}, out["sources"]
    # A row with no regression_reason, a reason that is not text and a row that is no object are not candidates and do not count.
    nameless = row(query_id=7, query_text=SQL)
    del nameless["regression_reason"]
    for other in (nameless, row(query_id=7, regression_reason=None), row(query_id=7, regression_reason=["cost"]), row(query_id=7, regression_reason=1),
                  "cost", None, ["cost"]):
        out = mod.prepare(prepare_input([finding(rows=[other, cost])]), env.config)
        assert out["no_request"] == [] and out["sources"]["cpu_regression-test-server-1"]["query_id"] == 8, (other, out)
    # Timeouts alone are no cost comparison either.
    out = mod.prepare(prepare_input([finding(rows=[row(query_id=7, regression_reason="timeouts"), cost])]), env.config)
    assert out["no_request"] == [] and out["sources"]["cpu_regression-test-server-1"]["query_id"] == 8, out


def case_every_rule_after_the_count_reads_the_cost_row(mod, env):
    other = row(query_id=7, database_name="OtherDb", query_text_truncated=True, regression_reason="errors")
    cost = row(query_id=8, query_text=COST_SQL)
    for rows in ([other, cost], [cost, other]):
        out = mod.prepare(prepare_input([finding(rows=rows)]), env.config)
        assert out["no_request"] == [], (rows, out["no_request"])
        assert out["sources"] == {"cpu_regression-test-server-1": {"server": "test-server-1", "database": "SourceDb", "query_id": 8}}, out
        assert [i["database"] for i in out["variants_inputs"]] == ["SourceDb"], out
    whole = row(query_id=7, regression_reason="errors")
    for cost, reason in ((row(query_id=8, query_text=COST_SQL, query_text_truncated=True),
                          "the query text in the data is a preview, not the whole text"),
                         (row(query_id=8, query_text=COST_SQL, database_name="OtherDb"),
                          "the query is not in the database that the copy was made from")):
        for rows in ([whole, cost], [cost, whole]):
            one_reason(mod, env, reason, findings=[finding(rows=rows)])


def case_two_cost_rows_with_one_query_id_in_two_databases_are_two(mod, env):
    # Query Store ids are only unique inside their database, so one query_id in two databases is two queries.
    one_reason(mod, env, "the page holds 2 cost regressions and the fix does not name one, so the query to test is not known",
               findings=[finding(rows=[row(query_id=7), row(query_id=7, database_name="OtherDb", query_text=COST_SQL)])])


def case_a_cost_and_errors_row_is_a_candidate(mod, env):
    # Lite joins the reasons with commas, in the order cost, timeouts, errors. The part is compared whole, with its padding stripped.
    for reason in ("cost,errors", "cost,timeouts,errors", "timeouts,cost", "errors, cost", " cost , errors "):
        out = mod.prepare(prepare_input([finding(rows=[row(query_id=9, regression_reason=reason)])]), env.config)
        assert out["status"] == "ok" and out["no_request"] == [], (reason, out)
        assert out["sources"]["cpu_regression-test-server-1"]["query_id"] == 9, (reason, out)


def case_a_page_with_no_cost_row_gets_no_request(mod, env):
    # Errors alone, timeouts alone and both: no cost comparison, so no CPU fix can be tested against the row.
    for reason in ("errors", "timeouts", "timeouts,errors", ""):
        one_reason(mod, env, NO_COST_ROW, findings=[finding(rows=[row(regression_reason=reason)])])
    # A part that only holds the letters is not the part cost.
    for reason in ("costly", "nocost", "cost_plan", "Cost", "COST", "cost errors", "cost;errors"):
        one_reason(mod, env, NO_COST_ROW, findings=[finding(rows=[row(regression_reason=reason)])])
    # A reason that is not text is a reason that is not cost: the key is there, so the rows do say they are listed.
    for value in (None, 1, True, ["cost"], {"cost": True}):
        one_reason(mod, env, NO_COST_ROW, findings=[finding(rows=[row(regression_reason=value)])])
    # A row with no reason beside a row with a reason that is not cost: the page does say why its rows are listed.
    nameless = row(query_id=9)
    del nameless["regression_reason"]
    one_reason(mod, env, NO_COST_ROW, findings=[finding(rows=[nameless, row(regression_reason="errors")])])
    # Several rows and none of them a cost row.
    one_reason(mod, env, NO_COST_ROW, findings=[finding(rows=[row(regression_reason="errors"), row(query_id=8, regression_reason="timeouts"), "cost"])])


def case_a_page_that_is_not_known_to_be_whole_gets_no_request(mod, env):
    # Only false says that the page was not cut. A cut page, a missing flag, null, 1 and "true" are not known to be whole.
    for flag in (True, None, 1, "true", "false", 0):
        one_reason(mod, env, CUT_PAGE, findings=[finding(slice_truncated=flag)])
    f = finding()
    del f["slice_truncated"]
    one_reason(mod, env, CUT_PAGE, findings=[f])
    # A cut page with no cost row says it was cut, not that it has none: a cost row could be in the part that was cut.
    one_reason(mod, env, CUT_PAGE, findings=[finding(rows=[row(regression_reason="errors")], slice_truncated=True)])
    one_reason(mod, env, CUT_PAGE, findings=[finding(rows=[row(), row(query_id=8, regression_reason="errors")], slice_truncated=True)])


def case_no_query_text_gets_no_request(mod, env):
    for text in (None, "   ", 5):
        one_reason(mod, env, "the data holds no query text", findings=[finding(rows=[row(query_text=text)])])


def case_no_query_id_gets_no_request(mod, env):
    for qid in (None, True, "7", 7.5):
        one_reason(mod, env, "the data holds no query_id", findings=[finding(rows=[row(query_id=qid)])])


def case_a_query_text_preview_gets_no_request(mod, env):
    preview = "the query text in the data is a preview, not the whole text"
    one_reason(mod, env, preview, findings=[finding(rows=[row(query_text_truncated=True)])])
    r = row()
    del r["query_text_truncated"]
    one_reason(mod, env, preview, findings=[finding(rows=[r])])


def case_an_original_that_meets_a_rule_that_is_always_applied_gets_no_request(mod, env):
    # The original runs first, as variant 1, in the session of the variants, so a rule that refuses a variant whatever the original
    # holds refuses the original too, and the finding gets no request with the reasons of the variants check.
    prefix = "the original query text meets a rule that the variants check always applies: "
    for label, text, wanted in (
            ("a USE after a dollar sign and two minus signs on one line", SQL + " AND 1 = $--1; USE master;", "the text holds USE"),
            ("a BEGIN TRANSACTION", SQL + ";\nBEGIN TRANSACTION;", "the text opens a transaction"),
            ("a write to the table of the harness", "UPDATE #original_results SET x = 1;", "#original_results"),
            ("a zero-width space", SQL + chr(0x200b), "zero-width or format character"),
            ("a procedure named by a variable", "EXEC @p;", "procedure that is named by a variable")):
        skipped, out = reasons_of(mod, env, findings=[finding(rows=[row(query_text=text)])])
        assert [s["finding_id"] for s in skipped] == ["cpu_regression-test-server-1"], (label, skipped)
        reason = skipped[0]["reason"]
        assert reason.startswith(prefix) and wanted in reason, (label, reason)
        assert out["variants_inputs"] == [] and out["continue"] is False, (label, out)


def case_an_original_that_gives_a_call_a_parameter_gets_no_request_and_a_quoted_name_does_not(mod, env):
    # The original runs with the compiled values of the list, as a variant does, so a call that is given a parameter is refused for it
    # with the reason of the variants check. The text of the list stands in front of the body, and the call rule reads the body: a
    # name in quoted text is no call, though a text that starts with ( reads each quoted part as a batch of its own.
    prefix = "the original query text meets a rule that the variants check always applies: "
    values = {"@p1": "(5)"}
    for label, body in (("a call with a parameter", "EXEC dbo.GetPosts @p1"), ("a call with a procedure number", "EXEC dbo.GetPosts;1@p1"),
                        ("a call with no EXEC", "dbo.GetPosts @p1")):
        skipped, out = reasons_of(mod, env, findings=[finding(rows=[row(query_text="(@p1 int)" + body, compiled_parameters=values)])])
        assert [s["finding_id"] for s in skipped] == [FID], (label, skipped)
        assert skipped[0]["reason"].startswith(prefix) and "gives it a variable" in skipped[0]["reason"], (label, skipped)
        assert out["variants_inputs"] == [], (label, out)
    quoted = "(@p1 int)SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = 'Foo @p1' AND p.OwnerUserId = @p1"
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=quoted, compiled_parameters=values)])]), env.config)
    assert out["no_request"] == [] and len(out["variants_inputs"]) == 1, out


def case_build_makes_no_request_for_an_original_that_meets_a_rule_that_is_always_applied(mod, env):
    # PR 32, round 1: `build` reads the findings of its input through the same function as `prepare`, so an input of `build` that
    # holds a refused original, with a check output that passed, makes no request. The check output is not read for it.
    text = SQL + " AND 1 = $--1; USE master;"
    out = run_build(mod, env, {FID: passed_check("x")}, findings=[finding(rows=[row(query_text=text)])], invs=[inv_entry()])
    assert out["requests"] == [] and out["continue"] is False, out
    assert [s["finding_id"] for s in out["no_request"]] == [FID], out["no_request"]
    assert "the text holds USE" in out["no_request"][0]["reason"], out["no_request"]


def case_another_database_gets_no_request(mod, env):
    for name in ("OtherDb", "sourcedb", None):
        one_reason(mod, env, "the query is not in the database that the copy was made from",
                   findings=[finding(rows=[row(database_name=name)])])


def case_a_finding_with_no_server_gets_no_request(mod, env):
    for server in (None, "", "  ", 5):
        one_reason(mod, env, "the finding names no server", findings=[finding(server=server)])
    f = finding()
    del f["server"]
    one_reason(mod, env, "the finding names no server", findings=[f])


def case_findings_with_one_id_get_no_request(mod, env):
    reason = "the id of the finding is used by more than one finding"
    twin_a, twin_b = finding(), finding(rows=[row(query_id=9, query_text=SQL + ", p.Title")])
    other = finding("cpu_regression-other")
    out = mod.prepare(prepare_input([twin_a, other, twin_b], invs=[inv_entry(), inv_entry("cpu_regression-other")]), env.config)
    assert out["no_request"] == [{"finding_id": FID, "reason": reason}, {"finding_id": FID, "reason": reason}], out["no_request"]
    assert [i["finding_id"] for i in out["variants_inputs"]] == ["cpu_regression-other"] and list(out["sources"]) == ["cpu_regression-other"]
    # Build derives the same, so no request carries the text of one row with the query_id of the other.
    built = run_build(mod, env, {FID: passed_check("x")}, findings=[twin_a, twin_b], invs=[inv_entry()])
    assert built["status"] == "empty" and built["requests"] == [], built
    assert built["no_request"] == [{"finding_id": FID, "reason": reason}, {"finding_id": FID, "reason": reason}], built["no_request"]


NO_VALUE = "the query has parameters with no compiled value in the data: {names} (a local variable of a procedure has no compiled value)"
NOT_A_FORM = "the compiled values in the data are not in a form that the wrapper writes: {names}"
NO_OBJECT = "the data holds no compiled values for the query's parameters"
NOT_TEXT = "a compiled value in the data is not text: {names}"
NOT_A_DATETIME = "the compiled value of a datetime parameter is not in the form the plan writes: {names}"
CUT_SHORT = ("the compiled value of a parameter may be cut short by the plan (256 UTF-16 units of a string or 127 bytes of a binary are kept): "
             "{names}")


def case_a_parameterized_query_needs_a_compiled_value_for_each_parameter(mod, env):
    text = "(@p1 int,@p2 decimal(10,2))SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Score > @p2"
    both = NO_VALUE.format(names="@p1, @p2")
    # A row with no object is not the local-variable case (#347, field-2): that is a name that the object lacks.
    one_reason(mod, env, NO_OBJECT, findings=[finding(rows=[row(query_text=text)])])
    for not_an_object in (None, [], "(5)", 5):
        one_reason(mod, env, NO_OBJECT, findings=[finding(rows=[row(query_text=text, compiled_parameters=not_an_object)])])
    one_reason(mod, env, both, findings=[finding(rows=[row(query_text=text, compiled_parameters={})])])
    one_reason(mod, env, NO_VALUE.format(names="@p2"),
               findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)"})])])
    one_reason(mod, env, NOT_TEXT.format(names="@p2"),
               findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)", "@p2": {"a": 1}})])])
    one_reason(mod, env, NO_VALUE.format(names="@x"),
               findings=[finding(rows=[row(query_text="(@p int,@x int)SELECT @p, @x", compiled_parameters={"@p": "(1)"})])])
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=text, compiled_parameters={"@P1": "(5)", "@p2": "(1.50)"})])]), env.config)
    assert out["sources"]["cpu_regression-test-server-1"]["parameters"] == [{"name": "@p1", "value": "(5)"}, {"name": "@p2", "value": "(1.50)"}]
    # A query that merely starts with a bracket is not parameterized.
    plain = "(SELECT 1 AS x) UNION ALL (SELECT 2)"
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=plain)])]), env.config)
    assert out["status"] == "ok" and "parameters" not in out["sources"]["cpu_regression-test-server-1"], out
    assert out["variants_inputs"][0]["original_sql"] == plain and "parameters" not in out["variants_inputs"][0], out
    one_reason(mod, env, "the parameter list of the query cannot be read",
               findings=[finding(rows=[row(query_text="(@p1 int SELECT 1")])])


def case_the_input_of_query_variants_holds_the_body_and_the_parameter_list(mod, env):
    # The agent writes variants of the body, and the list is given apart. A query with no list has no `parameters` key (#347).
    text = "(@p1 int,@p2 decimal(10,2))SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Score > @p2"
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)", "@p2": "(1.50)"})])]), env.config)
    assert out["variants_inputs"] == [{"finding_id": FID, "database": "SourceDb", "parameters": "@p1 int,@p2 decimal(10,2)",
                                       "original_sql": "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Score > @p2",
                                       "proposed_fix": FIX}], out["variants_inputs"]
    # Spaces inside the brackets are not part of the list, and the body keeps what follows the closing bracket as it is.
    spaced = "  ( @p1 int , @p2 nvarchar(40) ) \r\nSELECT 1"
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=spaced, compiled_parameters={"@p1": "(5)", "@p2": "N'x'"})])]), env.config)
    assert out["variants_inputs"][0]["parameters"] == "@p1 int , @p2 nvarchar(40)", out["variants_inputs"]
    assert out["variants_inputs"][0]["original_sql"] == " \r\nSELECT 1", out["variants_inputs"]
    out = mod.prepare(prepare_input(), env.config)
    assert out["variants_inputs"] == [{"finding_id": FID, "database": "SourceDb", "original_sql": SQL, "proposed_fix": FIX}], out


def case_a_parameter_list_that_cannot_be_split_exactly_gets_no_request(mod, env):
    reason = "the parameter list of the query cannot be read"
    for text in ("(@p1 int SELECT 1", "(@p1 int)", "(@p1 int)  \r\n ", "(@p1 varchar(5) = ')')SELECT 1", "(@p1 int,)SELECT 1"):
        one_reason(mod, env, reason, findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)"})])])


def case_the_parameters_keep_the_order_of_the_query(mod, env):
    text = "(@b int,@a varchar(10))SELECT p.Id FROM dbo.Posts AS p WHERE p.Score = @b AND p.Title = @a"
    out = mod.prepare(prepare_input([finding(rows=[row(query_text=text, compiled_parameters={"@a": "'x'", "@b": "(2)"})])]), env.config)
    assert out["sources"]["cpu_regression-test-server-1"]["parameters"] == [{"name": "@b", "value": "(2)"}, {"name": "@a", "value": "'x'"}], out


def case_a_compiled_value_that_is_not_text_gets_no_request(mod, env):
    # The value is the text of the plan, so a JSON number, bool, null, list or object is no compiled value (#347).
    text = "(@p1 float)SELECT p.Id FROM dbo.Posts AS p WHERE p.Score = @p1"
    # The reason is its own (#347, field-2): no word of a local variable, which is the case of a name that the object lacks.
    for bad in (float("nan"), float("inf"), float("-inf"), 5, 1.5, True, False, None, [], ["(5)"], {"a": 1}):
        one_reason(mod, env, NOT_TEXT.format(names="@p1"),
                   findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": bad})])])


# The forms of a compiled value that the wrapper writes, as the plan of SQL Server holds them: (the type of the parameter, the compiled
# value, what the batch holds after `@p = `). A number and money lose their one pair of brackets, and every other form stays as it is.
ACCEPTED_FORMS = [
    ("int", "(42)", "42"), ("int", "(-5)", "-5"), ("bit", "(1)", "1"), ("decimal(9,2)", "(12.50)", "12.50"),
    ("float", "(1.5000000000000000e+000)", "1.5000000000000000e+000"), ("money", "($12.5000)", "$12.5000"),
    ("money", "($-12.5000)", "$-12.5000"),
    ("nvarchar(20)", "N'it''s'", "N'it''s'"), ("nvarchar(20)", "N'abc'", "N'abc'"), ("nvarchar(20)", "N''", "N''"),
    ("varchar(20)", "'abc'", "'abc'"), ("nvarchar(40)", "N'x'';DROP TABLE t;--'", "N'x'';DROP TABLE t;--'"),
    # A datetime and a smalldatetime value is written with a T for the space: it reads the same under every language and date format.
    ("datetime", "'2026-02-01 10:30:00.000'", "'2026-02-01T10:30:00.000'"), ("DATETIME", "'2026-02-01 10:30:00.5'", "'2026-02-01T10:30:00.5'"),
    ("[datetime]", "'2026-02-01 10:30:00'", "'2026-02-01T10:30:00'"), ("smalldatetime", "'2026-02-01 10:30:00'", "'2026-02-01T10:30:00'"),
    ("[SmallDateTime]", "'2026-02-01 10:30:00'", "'2026-02-01T10:30:00'"), ("datetime", "NULL", "NULL"),
    # Every other type's value is written as it is, a string's included: a string that looks like a datetime is not changed.
    ("datetime2(3)", "'2026-01-13 10:30:00.123'", "'2026-01-13 10:30:00.123'"), ("datetime2", "'2026-01-13 10:30:00.1234567'", "'2026-01-13 10:30:00.1234567'"),
    ("datetimeoffset(3)", "'2026-01-13 10:30:00.123 +01:00'", "'2026-01-13 10:30:00.123 +01:00'"),
    # The T form of a datetimeoffset value fails with error 241, so the rewrite is chosen by the declared type, never by the look of the value.
    ("datetimeoffset(7)", "'2026-01-02 10:30:15.1234567 +05:30'", "'2026-01-02 10:30:15.1234567 +05:30'"),
    ("datetime", "'2026-01-02 10:30:15.123'", "'2026-01-02T10:30:15.123'"), ("smalldatetime", "'2026-01-02 10:30:00.000'", "'2026-01-02T10:30:00.000'"),
    ("nvarchar(40)", "N'2026-02-01 10:30:00.000'", "N'2026-02-01 10:30:00.000'"), ("varchar(40)", "'2026-02-01 10:30:00'", "'2026-02-01 10:30:00'"),
    ("date", "'2026-01-13'", "'2026-01-13'"), ("time(3)", "'10:30:00.123'", "'10:30:00.123'"),
    ("uniqueidentifier", "{guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'}", "{guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'}"),
    ("varbinary(8)", "0x0A0B", "0x0A0B"), ("varbinary(8)", "0x", "0x"), ("int", "NULL", "NULL"),
]
# Each is refused, with the reason that names the parameter. A quote that is not doubled, a `;` or text after a number, two pairs of
# brackets, a number with no brackets (a sql_variant has no base type), and a form in another letter case.
REFUSED_FORMS = [
    "N'it's'", "'a'b'", "'a''", "N'abc'; DROP TABLE t", "N'abc'\n", "'abc' ", " 'abc'", "N", "'", "",
    "(42);DROP TABLE t", "((42))", "(42) ", " (42)", "(42", "42)", "(4 2)", "(--5)", "(+5)", "(1.5e5)", "(1.5e+0;DROP)", "(٤٢)", "(1.)", "(.5)",
    "7", "-5", "12.50", "1.5e+000", "$12.5", "($12.5;DROP)", "($12.5)x", "(-$12.5)", "($)", "{guid'zz'}", "{guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'} ",
    "{guid'6F9619FF8B86D011B42D00C04FC964FF'}", "guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'", "0xZZ", "0x0A;DROP", "0x0A0B ", "0X0A", "x0A",
    "null", "Null", "NULL ", "NULL;", "n'abc'",
]


def case_a_compiled_value_in_each_accepted_form_is_written_to_the_batch(mod, env):
    for kind, value, written in ACCEPTED_FORMS:
        shutil.rmtree(env.reports, ignore_errors=True)
        payload = parameterized_payload(mod, env, f"(@p {kind})SELECT 1 WHERE @p IS NOT NULL", {"@p": value})
        assert payload["variants"][0]["variant_sql"] == (
            f"EXECUTE sys.sp_executesql N'SELECT 1 WHERE @p IS NOT NULL', N'@p {kind}', @p = {written};"), (value, payload)
        assert payload["parameters"] == [{"name": "@p", "value": value}], (value, payload)


def case_a_compiled_value_that_is_not_in_one_of_the_forms_gets_no_request(mod, env):
    text = "(@p1 int,@p2 nvarchar(20))SELECT 1 WHERE @p1 IS NOT NULL AND @p2 IS NOT NULL"
    for bad in REFUSED_FORMS:
        # The reason names the parameter whose value it is, and only that one.
        one_reason(mod, env, NOT_A_FORM.format(names="@p1"),
                   findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": bad, "@p2": "N'ok'"})])])
        one_reason(mod, env, NOT_A_FORM.format(names="@p2"),
                   findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(1)", "@p2": bad})])])
    one_reason(mod, env, NOT_A_FORM.format(names="@p1, @p2"),
               findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "7", "@p2": "N'it's'"})])])
    # A parameter with no value gets the other reason first.
    one_reason(mod, env, NO_VALUE.format(names="@p2"),
               findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "7"})])])


def case_compiled_values_with_names_that_differ_only_in_letter_case_get_no_request(mod, env):
    text = "(@p1 int)SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1"
    one_reason(mod, env, "the compiled values in the data have two names that differ only in letter case",
               findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)", "@P1": "(6)"})])])


def with_values(text, values):
    return [finding(rows=[row(query_text=text, compiled_parameters=values)])]


def case_a_compiled_value_that_the_plan_may_have_cut_gets_no_request(mod, env):
    # SQL Server keeps the first 256 UTF-16 units of a string and the first 127 bytes of a binary in the compiled value, and then closes
    # the quote, so a longer value reads as a whole literal of another value (#347, field-2).
    text = "(@p nvarchar(max))SELECT n = LEN(@p)"
    for value in ("N'" + "a" * 256 + "'", "'" + "a" * 256 + "'", "N'" + "a" * 255 + "''" + "'", "N'" + "a" * 300 + "'",
                  "0x" + "7A" * 127, "0x" + "7A" * 200):
        one_reason(mod, env, CUT_SHORT.format(names="@p"), findings=with_values(text, {"@p": value}))
    # The length is counted after each doubled quote is one quote: 128 quotes are 256 units in the literal and 128 in the value.
    for value in ("N'" + "a" * 255 + "'", "'" + "a" * 255 + "'", "N'" + "a" * 254 + "''" + "'", "N'" + "''" * 128 + "'", "0x" + "7A" * 126, "0x"):
        out = mod.prepare(prepare_input(with_values(text, {"@p": value})), env.config)
        assert len(out["variants_inputs"]) == 1 and out["no_request"] == [], (value, out["no_request"])
    one_reason(mod, env, CUT_SHORT.format(names="@a, @b"),
               findings=with_values("(@a nvarchar(max),@b varbinary(max))SELECT @a, @b", {"@a": "N'" + "a" * 256 + "'", "@b": "0x" + "7A" * 127}))
    one_reason(mod, env, CUT_SHORT.format(names="@b"),
               findings=with_values("(@a nvarchar(max),@b varbinary(max))SELECT @a, @b", {"@a": "N'a'", "@b": "0x" + "7A" * 127}))


ASTRAL = chr(0x1F600)


def case_a_compiled_value_of_256_utf16_units_gets_no_request(mod, env):
    # The plan keeps 256 UTF-16 units of an nvarchar value, and a character past U+FFFF is two of them (#347, field-1 and field-2). The
    # character is built from its code point, so this file holds none.
    text = "(@p nvarchar(max))SELECT n = LEN(@p)"
    for value in ("N'" + ASTRAL * 200 + "'", "N'" + "x" * 130 + ASTRAL * 70 + "'", "N'" + "x" * 255 + ASTRAL + "tail'",
                  "N'" + "a" * 230 + ASTRAL * 25 + "'", "N'" + "x" * 130 + ASTRAL * 63 + "'", "N'" + "x" * 255 + "?'", "N'" + ASTRAL * 128 + "'",
                  "'" + ASTRAL * 128 + "'"):
        one_reason(mod, env, CUT_SHORT.format(names="@p"), findings=with_values(text, {"@p": value}))
    # 255 units are not cut. A doubled quote is one unit, and the characters of the basic plane are one unit each.
    for value in ("N'" + "a" * 253 + ASTRAL + "'", "N'" + "é" * 255 + "'", "N'" + "中" * 255 + "'", "N'" + ASTRAL * 127 + "'",
                  "N'" + ASTRAL * 126 + "''" * 3 + "'"):
        out = mod.prepare(prepare_input(with_values(text, {"@p": value})), env.config)
        assert len(out["variants_inputs"]) == 1 and out["no_request"] == [], (value[:8], out["no_request"])


def case_a_lone_surrogate_in_a_compiled_value_does_not_stop_the_step(mod, env):
    # JSON can hold a lone surrogate (`\ud800`), which the count must not raise on (field-2).
    out = mod.prepare(prepare_input(with_values("(@p nvarchar(max))SELECT n = LEN(@p)", {"@p": "N'a\ud800b'"})), env.config)
    assert out["status"] in ("ok", "empty"), out


NOT_SYSTEM = "the parameter list names a type that is not a system type: {names}"
SYSTEM_KINDS = ["[DateTime]", "sys.int", "[sys].[int]", "SYS . INT", "[sys].[datetime]", "INT", "[int]", "int OUTPUT", "nvarchar(4000)",
                "nvarchar(max)", "decimal(18, 2)", "datetimeoffset(7)", "sql_variant", "sysname", "json", "vector(3)", "xml", "[Sys].[NVarChar](20)"]
FOREIGN_KINDS = ["dbo.dt_alias", "dbo.datetime", "[dbo].[datetime]", '"datetime"', "[dbo].[int]", "dbo.[int]", "[dbo].int", "int.x", "[int].[x]",
                 "sys.dt_alias", "[sys].[dt_alias]", "sys.sys.int", "sys.", "[ int ]", "[]", "integer", "datetime22", "int2", "dbo.tt READONLY",
                 "myalias", "[my alias]", "3"]


def case_a_declared_type_that_is_not_a_system_type_gets_no_request(mod, env):
    # The plan cache keeps the name of an alias type in the statement text, and an alias of datetime is not read as datetime, so its
    # value keeps its space and reads as another day under British (#347, field-1). Query Store writes the base type instead.
    when = "'2026-01-02 10:30:15.123'"
    one_reason(mod, env, NOT_SYSTEM.format(names="@p"), findings=with_values("(@p dbo.dt_alias)SELECT d = @p", {"@p": when}))
    for kind in FOREIGN_KINDS:
        one_reason(mod, env, NOT_SYSTEM.format(names="@p"), findings=with_values(f"(@p {kind})SELECT d = @p", {"@p": when}))
    one_reason(mod, env, NOT_SYSTEM.format(names="@p"), findings=with_values("(@p)SELECT d = @p", {"@p": when}))
    # Each name that has such a type, in the order of the list, and not the others.
    one_reason(mod, env, NOT_SYSTEM.format(names="@a, @c"),
               findings=with_values("(@a dbo.t,@b int,@c [x])SELECT @a, @b, @c", {"@a": "NULL", "@b": "(1)", "@c": "NULL"}))
    out = mod.prepare(prepare_input(with_values("(@p [DateTime], @q nvarchar(4000), @r decimal(18, 2), @s sys.int)SELECT @p, @q, @r, @s",
                                                {"@p": when, "@q": "N'a'", "@r": "(1.50)", "@s": "(1)"})), env.config)
    assert len(out["variants_inputs"]) == 1 and out["no_request"] == [], out["no_request"]
    for kind in SYSTEM_KINDS:
        out = mod.prepare(prepare_input(with_values(f"(@p {kind})SELECT @p", {"@p": "NULL"})), env.config)
        assert len(out["variants_inputs"]) == 1 and out["no_request"] == [], (kind, out["no_request"])


def case_a_datetime_with_the_sys_schema_takes_the_t_and_with_another_schema_gets_no_request(mod, env):
    # `sys.datetime` is the system type, so its value is written in the T form. The same name in another schema is not read (#347).
    for kind in ("sys.datetime", "[sys].[datetime]", "SYS.SMALLDATETIME", "[sys].[smalldatetime]"):
        shutil.rmtree(env.reports, ignore_errors=True)
        payload = parameterized_payload(mod, env, f"(@d {kind})SELECT 1 WHERE @d IS NOT NULL", {"@d": "'2026-02-01 10:30:00.000'"})
        assert payload["variants"][0]["variant_sql"].endswith("@d = '2026-02-01T10:30:00.000';"), (kind, payload)
    for kind in ("dbo.datetime", "[dbo].[datetime]", '"datetime"'):
        one_reason(mod, env, NOT_SYSTEM.format(names="@d"), findings=with_values(f"(@d {kind})SELECT @d", {"@d": "'2026-02-01 10:30:00.000'"}))


def case_a_datetime_parameter_with_capitals_in_its_name_takes_the_t(mod, env):
    payload = parameterized_payload(mod, env, "(@StartDate datetime)SELECT 1 WHERE @StartDate IS NOT NULL",
                                    {"@StartDate": "'2026-02-01 10:30:00.000'"})
    assert payload["variants"][0]["variant_sql"].endswith("@StartDate = '2026-02-01T10:30:00.000';"), payload


def case_a_datetime_output_parameter_takes_the_t(mod, env):
    # A word after the type (`OUTPUT`, `NULL`) does not hide it (field-2).
    for after in ("OUTPUT", "NULL", "OUT", "= NULL"):
        text = f"(@d datetime {after})SELECT @d = DATEADD(DAY, 1, @d)"
        shutil.rmtree(env.reports, ignore_errors=True)
        payload = parameterized_payload(mod, env, text, {"@d": "'2026-02-01 10:30:00.000'"})
        assert payload["variants"][0]["variant_sql"].endswith("@d = '2026-02-01T10:30:00.000';"), (after, payload)


def case_a_body_that_ends_with_a_string_or_a_name_gets_its_request(mod, env):
    for body in ("SELECT @i, N'@x'", "SELECT @i AS [x]", "SELECT @i AS \"x\"", "SELECT @i -- @x"):
        out = mod.prepare(prepare_input(with_values("(@i int)" + body, {"@i": "(1)"})), env.config)
        assert out["no_request"] == [] and len(out["variants_inputs"]) == 1, (body, out["no_request"])


def case_a_name_with_a_sign_or_a_letter_past_ascii_is_its_own_variable(mod, env):
    one_reason(mod, env, UNLISTED.format(names="@i$x, @i#y, @i@z, @iñ"),
               findings=with_values("(@i int)SELECT @i, @i$x, @i#y, @i@z, @iñ", {"@i": "(1)"}))


DATETIME_REFUSED = [
    "'2026-02-01'", "N'2026-02-01 10:30:00.000'", "'2026-02-01T10:30:00.000'", "'2026-02-01 10:30:00.1234'", "'2026-02-01 10:30:00.'",
    "'2026-02-01 10:30'", "'2026-02-01  10:30:00'", "'2026-02-01 10:30:00' ", " '2026-02-01 10:30:00'", "'٢٠٢٦-02-01 10:30:00'",
    "'02/01/2026 10:30:00'", "'2026-02-01 10:30:00';DROP", "'2026-02-01 10:30:00''", "'2026-02-01 10:30:00\n'", "''", "(5)", "7", "null", "NULL ",
    "{guid'6F9619FF-8B86-D011-B42D-00C04FC964FF'}", "0x0A0B",
]


def case_a_datetime_value_that_is_not_in_the_form_the_plan_writes_gets_no_request(mod, env):
    # The type is read from the list: datetime and smalldatetime, in any letter case and with the brackets of a name (#347, field-1).
    for kind in ("datetime", "smalldatetime", "[datetime]", "DateTime", "[SMALLDATETIME]"):
        text = f"(@d {kind},@p nvarchar(20))SELECT 1 WHERE @d IS NOT NULL AND @p IS NOT NULL"
        for bad in DATETIME_REFUSED:
            one_reason(mod, env, NOT_A_DATETIME.format(names="@d"), findings=with_values(text, {"@d": bad, "@p": "N'ok'"}))
    one_reason(mod, env, NOT_A_DATETIME.format(names="@a, @b"),
               findings=with_values("(@a datetime,@b smalldatetime)SELECT @a, @b", {"@a": "'2026-02-01'", "@b": "'2026-02-01 10:30:00.1234'"}))
    # The same texts are values of other types. datetime2, date and datetimeoffset read yyyy-mm-dd the same under every date format.
    for kind in ("datetime2(3)", "date", "datetimeoffset", "nvarchar(40)"):
        for good in ("'2026-02-01'", "'2026-02-01 10:30:00.1234'", "'2026-02-01 10:30'", "N'2026-02-01 10:30:00.000'"):
            out = mod.prepare(prepare_input(with_values(f"(@d {kind})SELECT @d", {"@d": good})), env.config)
            assert len(out["variants_inputs"]) == 1 and out["no_request"] == [], (kind, good, out["no_request"])


UNLISTED = "the query reads a variable that is not in its parameter list, such as a table variable or a table-valued parameter: {names}"
NO_READ = "the query text cannot be read for its variables"


def case_a_variable_that_is_not_in_the_list_gets_no_request(mod, env):
    # Query Store leaves a table-valued parameter and a table variable out of the list (#347, field-2).
    ids = "(@i int)SELECT p.Id FROM dbo.Posts AS p JOIN @ids AS i ON i.Id = p.Id WHERE p.Score = @i"
    one_reason(mod, env, UNLISTED.format(names="@ids"), findings=with_values(ids, {"@i": "(1)"}))
    # Each name once, in the order that it first stands, and a name is the list's without regard to letter case.
    one_reason(mod, env, UNLISTED.format(names="@Zed, @a"), findings=with_values("(@i int)SELECT @Zed, @I, @a, @zed, @a", {"@i": "(1)"}))
    # Text that is no variable is not read, and the variable after it is: a line comment ends at the line end (a line feed or a
    # carriage return), a comment in a comment does not end the outer one, and a doubled ] does not end a bracketed name.
    for body in ("SELECT @@ROWCOUNT, @@spid, @ids", "SELECT N'@x', [@w], \"@v\", 'it''s @q', @ids", "SELECT [a]]@u], @ids",
                 "SELECT 1 -- @y\n, @ids", "SELECT 1 -- @y\r, @ids", "SELECT 1 /* @a */ , @ids", "SELECT 1 /* a /* @b */ @c */ , @ids"):
        one_reason(mod, env, UNLISTED.format(names="@ids"), findings=with_values("(@i int)" + body, {"@i": "(1)"}))


def case_names_that_are_not_variables_do_not_stop_the_request(mod, env):
    body = ("SELECT @@ROWCOUNT AS r, N'@x' AS s, 'it''s @q' AS t, [@w] AS w, [a]]@u] AS u, \"@v\" AS v, @i AS i -- @y\n"
            "FROM dbo.Posts /* @z /* @nested */ @still */ WHERE Score = @I -- @last")
    out = mod.prepare(prepare_input(with_values("(@i int)" + body, {"@i": "(1)"})), env.config)
    assert out["no_request"] == [] and [v["original_sql"] for v in out["variants_inputs"]] == [body], out


def case_a_body_that_cannot_be_read_to_its_end_gets_no_request(mod, env):
    # An open quote, bracket or comment: the scan does not know where the text ends, so what it saw is not all the variables.
    for body in ("SELECT 'open", "SELECT N'a'' ", "SELECT [open", "SELECT [a]] ", "SELECT \"open", "SELECT 1 /* open", "SELECT 1 /* a /* b */"):
        one_reason(mod, env, NO_READ, findings=with_values("(@i int)" + body, {"@i": "(1)"}))


def case_a_list_with_two_names_that_differ_only_in_letter_case_gets_no_request(mod, env):
    reason = "the parameter list has two names that differ only in letter case"
    one_reason(mod, env, reason, findings=with_values("(@a int,@A int)SELECT a = @a, b = @A", {"@a": "(1)"}))
    one_reason(mod, env, reason, findings=with_values("(@x int,@b int,@B int)SELECT @x, @b, @B", {"@x": "(1)", "@b": "(2)"}))


def case_a_comment_in_the_parameter_list_gets_no_request(mod, env):
    # The scan for the closing bracket reads no comment, so a bracket in one ends the list in the wrong place (#347, field-1).
    for text in ("(@p int /* ) */, @q int)SELECT @p, @q", "(@p int -- )\n, @q int)SELECT @p, @q"):
        one_reason(mod, env, "the parameter list of the query cannot be read", findings=with_values(text, {"@p": "(1)", "@q": "(2)"}))


BS_REASON = ("the {what} holds a backslash directly before a line break, which SQL Server joins with the next line inside the constant "
             "that wraps it in the batch of the fix test, so the batch would run another text")
BS_ORIGINAL_CASE = "a_backslash_before_a_line_break_in_the_original_of_a_wrapped_query_gets_no_request"
BS_LIST_CASE = "a_backslash_before_a_line_break_in_the_parameter_list_gets_no_request"
BS_VALUE_CASE = "a_backslash_before_a_line_break_in_a_compiled_value_gets_no_request"


def case_a_backslash_before_a_line_break_in_the_original_of_a_wrapped_query_gets_no_request(mod, env):
    # The wrapper writes the body inside N'...', where SQL Server joins a backslash and a line break with the next line, so variant 1 would
    # run another text than the query that regressed (#470, field-2 review of PR 510). LF, CR LF and a lone CR each.
    for br in ("\\\n", "\\\r\n", "\\\r"):
        text = "(@p int)SELECT a = 1 -- C:" + br + ", b = @p"
        one_reason(mod, env, BS_REASON.format(what="original text"), findings=with_values(text, {"@p": "(5)"}))
    # A backslash that no line break follows joins nothing, and a query with no parameter list is not wrapped.
    for text in ("(@p int)SELECT a = 'C:\\temp', b = @p", "(@p int)SELECT a = 1 -- C:\\ \n, b = @p", "(@p int)SELECT a = 1 -- C:\n\\temp, b = @p"):
        out = mod.prepare(prepare_input(with_values(text, {"@p": "(5)"})), env.config)
        assert out["no_request"] == [] and [v["original_sql"] for v in out["variants_inputs"]] == [text[len("(@p int)"):]], out
    # A query with no list is not wrapped, so the wrapper rule does not apply. The rule that refuses a variant with the pair whatever the
    # original holds reads the original too, so it gives the finding no request, with that rule's own reason.
    unwrapped = "SELECT a = 1 -- C:\\\n, b = 2"
    [skipped] = mod.prepare(prepare_input([finding(rows=[row(query_text=unwrapped)])]), env.config)["no_request"]
    assert skipped["reason"].startswith("the original query text meets a rule that the variants check always applies: the text holds a backslash"), skipped


def case_a_backslash_before_a_line_break_in_the_parameter_list_gets_no_request(mod, env):
    # The list is written inside N'...' as the second argument of sp_executesql (#470).
    for br in ("\\\n", "\\\r\n", "\\\r"):
        text = "(@p int" + br + ",@q int)SELECT a = @p, b = @q"
        one_reason(mod, env, BS_REASON.format(what="parameter list"), findings=with_values(text, {"@p": "(1)", "@q": "(2)"}))
    out = mod.prepare(prepare_input(with_values("(@p int \\ \n,@q int)SELECT a = @p, b = @q", {"@p": "(1)", "@q": "(2)"})), env.config)
    assert out["no_request"] == [], out
    # The pair at the end of the list, before the closing bracket: the list is read as written, with its ends not yet trimmed (field-1, round 2).
    for br in ("\\\n", "\\\r", "\\\r\n", "\\\r\n  "):
        one_reason(mod, env, BS_REASON.format(what="parameter list"), findings=with_values("(@p int" + br + ")SELECT b = @p", {"@p": "(5)"}))


def case_a_backslash_before_a_line_break_in_a_compiled_value_gets_no_request(mod, env):
    # A value is written as `@p = N'a\<LF>b'`, a constant of the batch that joins the lines, so the copy gets another value than the
    # plan compiled (#470). The reason names the parameters whose value holds the pair, and only those.
    text = "(@p nvarchar(50),@q nvarchar(50))SELECT a = @p, b = @q"
    for value in ("N'a\\\nb'", "'a\\\r\nb'", "N'a\\\rb'"):
        one_reason(mod, env, BS_REASON.format(what="compiled value of @p"), findings=with_values(text, {"@p": value, "@q": "N'ok'"}))
        one_reason(mod, env, BS_REASON.format(what="compiled value of @q"), findings=with_values(text, {"@p": "N'ok'", "@q": value}))
    # A value stored under another letter case than the list's name is read as that name's value (field-2, round 2).
    one_reason(mod, env, BS_REASON.format(what="compiled value of @p"),
               findings=with_values("(@p nvarchar(50))SELECT a = @p", {"@P": "N'a\\\nb'"}))
    one_reason(mod, env, BS_REASON.format(what="compiled value of @p, @q"),
               findings=with_values(text, {"@p": "N'a\\\nb'", "@q": "N'c\\\nd'"}))
    # A backslash that no line break follows is a value like any other.
    out = mod.prepare(prepare_input(with_values(text, {"@p": "N'C:\\temp\\'", "@q": "N'a\\ \nb'"})), env.config)
    assert out["no_request"] == [] and out["sources"]["cpu_regression-test-server-1"]["parameters"] == [
        {"name": "@p", "value": "N'C:\\temp\\'"}, {"name": "@q", "value": "N'a\\ \nb'"}], out


def case_no_settings_file_is_a_precondition_that_names_the_path(mod, env):
    env.settings_path.unlink()
    out = mod.prepare(prepare_input(), env.config)
    text = str(env.settings_path)
    assert out["status"] == "precondition" and out["continue"] is False and out["variants_inputs"] == [], out
    assert out["messages"] == [f"the fix test settings file {text} is missing or cannot be read"], out["messages"]
    env.settings_path.write_text(json.dumps({**SETTINGS, "copy_of": " ", "server": 3}), encoding="utf-8")
    out = mod.prepare(prepare_input(), env.config)
    assert out["messages"] == [f"the fix test settings file {text} has no usable server, copy_of"], out["messages"]
    env.settings_path.write_text(json.dumps({**SETTINGS, "approver_key_owner": ""}), encoding="utf-8")
    out = mod.prepare(prepare_input(), env.config)
    assert out["messages"] == [f"the fix test settings file {text} has no usable approver_key_owner"], out["messages"]


def case_a_settings_file_that_reads_two_ways_or_names_the_source_as_the_copy_is_refused(mod, env):
    text = str(env.settings_path)
    padded = {**SETTINGS, "database": " CopyDb ", "approver_key_owner": "test.approver\n"}
    env.settings_path.write_text(json.dumps(padded), encoding="utf-8")
    out = mod.prepare(prepare_input(), env.config)
    assert out["messages"] == [f"the fix test settings file {text} has no usable database, approver_key_owner"], out["messages"]
    slashed = {**SETTINGS, "server": "test-instance/Other", "database": "Copy/Db"}
    env.settings_path.write_text(json.dumps(slashed), encoding="utf-8")
    out = mod.prepare(prepare_input(), env.config)
    assert out["messages"] == [f"the fix test settings file {text} has no usable server, database"], out["messages"]
    # The copy is the source: the same name, and the same name in another letter case.
    for name in ("SourceDb", "sourcedb"):
        env.settings_path.write_text(json.dumps({**SETTINGS, "database": name}), encoding="utf-8")
        out = mod.prepare(prepare_input(), env.config)
        assert out["status"] == "precondition" and out["variants_inputs"] == [], out
        assert out["messages"] == [f"the fix test settings file {text} names the source database as the copy"], out["messages"]
        built = run_build(mod, env, {FID: passed_check("x")})
        assert built["status"] == "precondition" and built["messages"] == out["messages"], built
        assert not env.reports.exists()


def case_the_settings_file_is_the_one_the_config_names_with_a_home_folder(mod, env):
    assert CONFIG["fix_test"]["settings_file"] == "~/.step-runner/fix-test.json"
    assert mod.expand("~/.step-runner/fix-test.json") == Path.home() / ".step-runner" / "fix-test.json"
    assert mod.expand("~\\a.json") == Path.home() / "a.json"
    assert "server" not in json.dumps(CONFIG["fix_test"]).replace("settings_file", "")


def case_the_run_key_must_be_a_window_key(mod, env):
    message = "run_key must be the window key of the run, as 2026-12-05T06Z"
    keys = ["n8n-123-2026-01-15T07:00:00Z", KEY + "x", KEY + "\n", "x" + KEY, "٢٠٢٦-01-15T06Z", 5, None]
    for key in keys:
        for out in (mod.prepare(prepare_input(key=key), env.config),
                    mod.build({"run_key": key, "build": {"findings": []}, "investigations": [], "variants_checks": {},
                               "resume_url": URL}, env.config)):
            assert out["status"] == "precondition" and out["messages"] == [message], (key, out)


def case_nan_and_infinity_in_the_input_are_refused_by_the_reader(mod, env):
    import contextlib
    import io

    class Out(io.StringIO):
        def reconfigure(self, **kw):
            pass

    for constant in ("NaN", "Infinity", "-Infinity"):
        path = env.dir / "in.json"
        path.write_text('{"run_key": "' + KEY + '", "build": {"findings": [{"id": "a", "data": {"x": ' + constant + '}}]}}', encoding="utf-8")
        for command in ("prepare", "build"):
            out = Out()
            with contextlib.redirect_stdout(out):
                code = mod.main(["build_approvals.py", command, str(path)])
            assert code == 1 and json.loads(out.getvalue()) == {
                "status": "precondition", "continue": False,
                "messages": [f"the input is not valid JSON: {constant} is not a JSON number"]}, (command, constant, out.getvalue())


# ---- build ----

FID = "cpu_regression-test-server-1"
CHANGED = [finding(rows=[row(query_text=SQL + ", p.Title")])]
HINT = f". To get a fresh request, move both {KEY}.approval.json and {KEY}.approval-requests.json out of the report folder"
MISMATCH = "the record of this night holds a request for this finding with another source, copy or original text" + HINT
HASH_OR_ID = "the stored request ID and payload_hash are not the ones of its action and this run key" + HINT
APPROVAL_FILES = [f"{KEY}.approval-requests.json", f"{KEY}.approval.json"]
EARLIER = "the earlier approval file {path} was moved aside to {aside}: do not sign it, because this run made no request"


def passed_check(*names):
    return {"status": "ok", "continue": True, "reasons": [], "messages": [],
            "variants": [{"variant_name": n, "variant_sql": f"SELECT p.Id FROM dbo.Posts AS p /* {n} */", "why": "Test text."} for n in names]}


def run_build(mod, env, checks, findings=None, invs=None, **more):
    """build takes the input of prepare plus the checks, and no output of prepare."""
    doc = {**prepare_input(findings, invs), "variants_checks": checks, "resume_url": URL, "now": NOW}
    return mod.build({**doc, **more}, env.config)


def two_findings():
    return [finding("cpu_regression-a"), finding("cpu_regression-b", rows=[row(query_id=9, query_text=SQL + ", p.Title")])]


def case_a_finding_with_two_passed_variants_builds_exactly_the_expected_action(mod, env):
    out = run_build(mod, env, {FID: passed_check("first", "second")})
    assert out["status"] == "ok" and out["continue"] is True and out["no_request"] == [] and out["messages"] == [], out
    expected = {"kind": "compare_query_variants", "target": "test-instance/CopyDb",
                "payload": {"finding_id": FID,
                            "source": {"server": "test-server-1", "database": "SourceDb", "query_id": 7},
                            "copy": {"server": "test-instance", "database": "CopyDb"}, "runs": 3, "result_columns": None,
                            "variants": [{"variant_id": 1, "variant_name": "original", "variant_sql": SQL},
                                         {"variant_id": 2, "variant_name": "first", "variant_sql": "SELECT p.Id FROM dbo.Posts AS p /* first */"},
                                         {"variant_id": 3, "variant_name": "second", "variant_sql": "SELECT p.Id FROM dbo.Posts AS p /* second */"}]}}
    [item] = out["requests"]
    req = item["request"]
    assert req["action"] == expected, req["action"]
    digest = approval_gate.payload_hash(expected)
    assert req["payload_hash"] == digest and req["request_id"] == approval_gate.request_id_for(KEY, digest)
    assert req["run_key"] == KEY and req["resume_url"] == URL and req["approvers"] == ["test.approver"], req
    assert req["created_at"] == NOW and req["expires_at"] == "2026-01-15T09:00:00Z", req
    assert item["finding_id"] == FID and item["shows"].startswith("Approve this action? Request ")


def case_the_source_and_the_original_text_come_only_from_the_findings(mod, env):
    # A prepare output in the input, as an older wiring gave it, sets neither the source nor the original text.
    tampered = {"status": "ok", "continue": True,
                "variants_inputs": [{"finding_id": FID, "database": "OtherDb", "original_sql": "SELECT 99", "proposed_fix": FIX}],
                "sources": {FID: {"server": "other-server", "database": "OtherDb", "query_id": 99}}}
    out = run_build(mod, env, {FID: passed_check("first")}, prepare=tampered)
    payload = out["requests"][0]["request"]["action"]["payload"]
    assert payload["source"] == {"server": "test-server-1", "database": "SourceDb", "query_id": 7}, payload
    assert payload["variants"][0] == {"variant_id": 1, "variant_name": "original", "variant_sql": SQL}, payload


def case_a_source_that_is_not_in_the_database_of_the_copy_gets_no_request(mod, env):
    # What a settings file or a derivation that changed between two steps would give: build checks it again.
    real = mod.derive

    def tampered(doc, config, path=None):
        derived, err = real(doc, config, path)
        derived["sources"] = {k: {**v, "database": "AnotherDb"} for k, v in derived["sources"].items()}
        return derived, err

    mod.derive = tampered
    try:
        out = run_build(mod, env, {FID: passed_check("first")})
    finally:
        mod.derive = real
    reason = "the query is not in the database that the copy was made from"
    assert out["status"] == "empty" and out["requests"] == [], out
    assert out["no_request"] == [{"finding_id": FID, "reason": reason}] and out["messages"] == [f"{FID}: no request. {reason}"], out
    assert not env.reports.exists()


def case_the_original_text_keeps_its_spaces_at_the_ends(mod, env):
    text = "  " + SQL + "\r\n  "
    out = run_build(mod, env, {FID: passed_check("first")}, findings=[finding(rows=[row(query_text=text)])])
    assert out["requests"][0]["request"]["action"]["payload"]["variants"][0]["variant_sql"] == text, out


def case_a_variant_named_original_gets_no_request(mod, env):
    # The variants check runs again on each passed variant and refuses the name, so the entry holds the reason of the check.
    reason = "a passed variant does not pass the variants check again"
    for name in ("original", " Original ", "ORIGINAL"):
        out = run_build(mod, env, {FID: passed_check("first", name)})
        assert out["status"] == "empty" and out["continue"] is False and out["requests"] == [], out
        assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok", "reasons": [
            f"variant '{name}': the name is 'original', which labels the original text, so a variant may not carry it"]}], out["no_request"]
        assert out["messages"] == [f"{FID}: no request. {reason}"], out["messages"]
        assert not env.reports.exists()
    # Another finding of the same run still gets its request, and a name that only holds the word is a name of its own.
    out = run_build(mod, env, {"cpu_regression-a": passed_check("original"), "cpu_regression-b": passed_check("originals")},
                    findings=two_findings())
    assert [r["finding_id"] for r in out["requests"]] == ["cpu_regression-b"], out


def case_a_name_that_is_not_ascii_gets_no_request(mod, env):
    # A Cyrillic o and full-width letters look like the name of variant 1 where the approver reads it, and no letter-case fold
    # or NFKC makes the first the same (#57).
    reason = "a passed variant does not pass the variants check again"
    for name in ("\u043eriginal", "\uff4f\uff52\uff49\uff47\uff49\uff4e\uff41\uff4c", " caf\u00e9 "):
        out = run_build(mod, env, {FID: passed_check("first", name)})
        assert out["status"] == "empty" and out["requests"] == [], (name, out)
        assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok", "reasons": [
            f"variant '{name}': the name holds a character that is not ASCII, which can look like another letter, so a variant "
            "name must be ASCII"]}], (name, out["no_request"])
        assert not env.reports.exists()


def case_a_parameterized_query_carries_its_compiled_values_in_the_action(mod, env):
    text = "(@p1 int)SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1"
    out = run_build(mod, env, {FID: passed_check("first")}, findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)"})])])
    payload = out["requests"][0]["request"]["action"]["payload"]
    assert payload["parameters"] == [{"name": "@p1", "value": "(5)"}], payload
    assert payload["variants"][0]["variant_sql"] == ("EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1', "
                                                     "N'@p1 int', @p1 = 5;"), payload


def case_the_approval_file_is_one_the_signer_accepts(mod, env):
    out = run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y", "z")}, findings=two_findings())
    assert [r["finding_id"] for r in out["requests"]] == ["cpu_regression-a", "cpu_regression-b"], out
    path = Path(out["approval_file"])
    assert path == env.reports / f"{KEY}.approval.json", path
    doc = json.loads(path.read_text(encoding="utf-8"))
    problems, expires = sign_approval.file_problems(doc)
    assert problems == [] and expires is not None, problems
    assert doc["run_key"] == KEY and doc["resume_url"] == URL and doc["expires_at"] == "2026-01-15T09:00:00Z"
    # The end of the engine's wait is 60 s after the limit of the requests (#285), and the signer's file does not hold it.
    assert out["wait_until"] == "2026-01-15T09:01:00Z" and "wait_until" not in doc, (out["wait_until"], sorted(doc))
    assert [r["request_id"] for r in doc["requests"]] == [r["request"]["request_id"] for r in out["requests"]]
    assert sorted(doc["requests"][0]) == ["action", "payload_hash", "request_id", "shows"]
    assert sorted(p.name for p in env.reports.iterdir()) == APPROVAL_FILES


def case_a_failed_check_or_a_missing_check_gets_no_request_with_its_reasons(mod, env):
    refused = {"status": "ok", "continue": False, "variants": [], "reasons": ["variant 'a': empty"], "messages": []}
    out = run_build(mod, env, {"cpu_regression-a": refused}, findings=two_findings())
    assert out["status"] == "empty" and out["continue"] is False and "approval_file" not in out and "wait_until" not in out, out
    assert out["no_request"] == [
        {"finding_id": "cpu_regression-a", "reason": "the variants check did not pass", "status": "ok", "reasons": ["variant 'a': empty"]},
        {"finding_id": "cpu_regression-b", "reason": "no query-variants check output was given for this finding"}], out["no_request"]
    assert not env.reports.exists() or list(env.reports.iterdir()) == []
    error = {"status": "error", "continue": False, "variants": [], "reasons": [], "messages": ["the CLI failed"]}
    out = run_build(mod, env, {"cpu_regression-a": error, "cpu_regression-b": passed_check("y")}, findings=two_findings())
    assert [r["finding_id"] for r in out["requests"]] == ["cpu_regression-b"], out
    assert out["no_request"] == [{"finding_id": "cpu_regression-a", "reason": "the variants check did not pass", "status": "error",
                                  "reasons": ["the CLI failed"]}], out["no_request"]
    # Variants with a status that is not ok, or with continue false, are no request either.
    not_ok = {**passed_check("y"), "status": "error"}
    no_go = {**passed_check("y"), "continue": False}
    (env.reports / f"{KEY}.approval.json").unlink()  # else the request of b is the one of the second run, made again
    (env.reports / f"{KEY}.approval-requests.json").unlink()
    out = run_build(mod, env, {"cpu_regression-a": not_ok, "cpu_regression-b": no_go}, findings=two_findings())
    assert out["requests"] == [] and [n["status"] for n in out["no_request"]] == ["error", "ok"], out


def case_a_check_that_is_not_a_go_by_the_word_true_gets_no_request(mod, env):
    # An empty list of passed variants, a variants value that is not a list, and 1 or "true" as continue.
    for check in ({**passed_check("y"), "variants": []}, {**passed_check("y"), "variants": "SELECT 1"},
                  {**passed_check("y"), "continue": 1}, {**passed_check("y"), "continue": "true"}):
        out = run_build(mod, env, {FID: check})
        assert out["status"] == "empty" and out["requests"] == [], out
        assert [(n["finding_id"], n["reason"]) for n in out["no_request"]] == [(FID, "the variants check did not pass")], out
        assert not env.reports.exists()


def case_a_malformed_check_is_a_precondition_that_names_the_variant(mod, env):
    good = passed_check("x")
    shapes = ["text", None, ["a"], {"variant_name": "a"}, {"variant_sql": "SELECT 1"},
              {"variant_name": 5, "variant_sql": "SELECT 1"}, {"variant_name": "a", "variant_sql": 5},
              {"variant_name": "a", "variant_sql": "  "}, {"variant_name": " ", "variant_sql": "SELECT 1"}]
    for bad in shapes:
        out = run_build(mod, env, {FID: {**good, "variants": [good["variants"][0], bad]}})
        assert out == {"status": "precondition", "continue": False, "requests": [], "no_request": [], "messages": [
            f"{FID}: variant 2 of the variants check is not an object with variant_name and variant_sql as text"]}, (bad, out)
        assert not env.reports.exists()
    # A check output that is no object is no check output.
    for check in ("text", ["a"], 5):
        out = run_build(mod, env, {FID: check})
        assert out["no_request"] == [{"finding_id": FID, "reason": "no query-variants check output was given for this finding"}], out


def case_a_rerun_gives_the_same_request_ids_and_replaces_the_file(mod, env):
    checks = {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}
    first = run_build(mod, env, checks, findings=two_findings())
    old = Path(first["approval_file"]).read_text(encoding="utf-8")
    second = run_build(mod, env, checks, findings=two_findings(), resume_url="http://127.0.0.1:5678/webhook-waiting/5678",
                       now="2026-01-15T07:30:00Z")
    assert [r["request"]["request_id"] for r in first["requests"]] == [r["request"]["request_id"] for r in second["requests"]]
    new = Path(second["approval_file"]).read_text(encoding="utf-8")
    # The end of the wait follows the clock of the run that wrote the file, not the first run's.
    assert (first["wait_until"], second["wait_until"]) == ("2026-01-15T09:01:00Z", "2026-01-15T09:31:00Z"), (first["wait_until"], second["wait_until"])
    assert new != old and json.loads(new)["resume_url"].endswith("/5678"), new
    assert sorted(p.name for p in env.reports.iterdir()) == APPROVAL_FILES
    assert second["messages"] == [], second["messages"]


def case_a_file_that_the_signer_would_refuse_is_not_written(mod, env):
    out = run_build(mod, env, {FID: passed_check("x")}, resume_url="http://other-host:5678/w/1")
    assert out["status"] == "precondition" and out["continue"] is False and out["requests"] == [], out
    assert out["messages"] == ["the approval file would be refused by the signer: "
                               "resume_url is a plain http link to a host other than 127.0.0.1, ::1 or localhost"], out["messages"]
    assert not env.reports.exists()


def case_a_run_that_builds_nothing_moves_the_earlier_file_aside(mod, env):
    path, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    second_aside = env.reports / f"{KEY}.approval.replaced.2.json"
    refused = {"status": "ok", "continue": False, "variants": [], "reasons": ["variant 'a': empty"], "messages": []}
    # No request (status empty): the earlier file is moved aside and the run says so.
    first = run_build(mod, env, {FID: passed_check("x")})
    old = path.read_text(encoding="utf-8")
    # (The finding changed since the first run, so the stored request is not reused and this run makes none.)
    out = run_build(mod, env, {FID: refused}, findings=CHANGED)
    assert out["status"] == "empty" and "approval_file" not in out, out
    assert out["no_request"] == [{"finding_id": FID, "reason": MISMATCH}], out["no_request"]
    assert out["messages"] == [EARLIER.format(path=path, aside=aside)], out["messages"]
    assert not path.exists() and aside.read_text(encoding="utf-8") == old
    # A file that the signer would refuse (status precondition): the file of the run before is moved aside too, and the first
    # aside file stays as it is (#56).
    run_build(mod, env, {FID: passed_check("x")}, resume_url="http://127.0.0.1:5678/webhook-waiting/5678")
    newer = path.read_text(encoding="utf-8")
    assert newer != old
    out = run_build(mod, env, {FID: passed_check("x")}, resume_url="http://other-host:5678/w/1")
    assert out["status"] == "precondition", out
    assert out["messages"] == ["the approval file would be refused by the signer: "
                               "resume_url is a plain http link to a host other than 127.0.0.1, ::1 or localhost",
                               EARLIER.format(path=path, aside=second_aside)], out["messages"]
    assert not path.exists() and aside.read_text(encoding="utf-8") == old and second_aside.read_text(encoding="utf-8") == newer
    # A run with no earlier file has nothing to move and says nothing of it. (A planned rerun moves the record out as well.)
    (env.reports / f"{KEY}.approval-requests.json").unlink()
    out = run_build(mod, env, {FID: refused})
    assert out["messages"] == [f"{FID}: no request. the variants check did not pass"], out["messages"]
    assert first["status"] == "ok"


def case_a_second_move_aside_never_overwrites_the_first(mod, env):
    path = env.reports / f"{KEY}.approval.json"
    asides = [env.reports / f"{KEY}.approval.replaced.json"] + [env.reports / f"{KEY}.approval.replaced.{n}.json" for n in (2, 3)]
    refused = {"status": "ok", "continue": False, "variants": [], "reasons": ["variant 'a': empty"], "messages": []}
    written = []
    for n, aside in enumerate(asides):
        # Each earlier file differs (another link), so a file that was overwritten shows in the text of its aside file.
        run_build(mod, env, {FID: passed_check("x")}, resume_url=f"http://127.0.0.1:5678/webhook-waiting/{n}")
        written.append(path.read_text(encoding="utf-8"))
        out = run_build(mod, env, {FID: refused}, findings=CHANGED)
        assert out["messages"] == [EARLIER.format(path=path, aside=aside)], (n, out["messages"])
        assert not path.exists()
        assert [a.read_text(encoding="utf-8") for a in asides[:n + 1]] == written, n
    assert sorted(p.name for p in env.reports.iterdir()) == sorted([a.name for a in asides] + [f"{KEY}.approval-requests.json"])
    # A name that is taken by a folder is taken too: the move goes to the next name.
    run_build(mod, env, {FID: passed_check("x")})
    (env.reports / f"{KEY}.approval.replaced.4.json").mkdir()
    out = run_build(mod, env, {FID: refused}, findings=CHANGED)
    assert out["messages"] == [EARLIER.format(path=path, aside=env.reports / f"{KEY}.approval.replaced.5.json")], out["messages"]


def case_a_file_that_cannot_be_moved_aside_is_named(mod, env):
    path = env.reports / f"{KEY}.approval.json"
    refused = {"status": "ok", "continue": False, "variants": [], "reasons": ["variant 'a': empty"], "messages": []}
    run_build(mod, env, {FID: passed_check("x")})
    real = mod.os.replace

    def refuse(src, dst):
        raise PermissionError("in the way")

    mod.os.replace = refuse
    try:
        out = run_build(mod, env, {FID: refused}, findings=CHANGED)
    finally:
        mod.os.replace = real
    assert out["status"] == "empty" and path.exists(), out
    assert out["messages"] == [f"the earlier approval file {path} could not be moved aside (PermissionError): do not sign it, "
                               "because this run made no request"], out["messages"]


def case_build_needs_the_settings_file_and_its_inputs(mod, env):
    env.settings_path.unlink()
    out = run_build(mod, env, {FID: passed_check("x")})
    assert out["status"] == "precondition" and out["messages"] == [
        f"the fix test settings file {env.settings_path} is missing or cannot be read"], out
    out = run_build(mod, env, {}, resume_url=" ")
    assert out["status"] == "precondition" and out["messages"] == ["resume_url is required"], out
    out = run_build(mod, env, [], resume_url=URL)
    assert out["status"] == "precondition" and out["messages"] == ["variants_checks (an object) is required"], out
    out = mod.build({"run_key": KEY, "variants_checks": {}, "resume_url": URL}, env.config)
    assert out["status"] == "precondition" and out["messages"] == ["build (with findings) and investigations (a list) are required"], out
    out = run_build(mod, env, {}, now="2026-01-15T07:00:00")
    assert out["status"] == "precondition" and out["messages"] == [
        "a time with no UTC offset or Z is not accepted here: '2026-01-15T07:00:00'"], out


def case_a_prepare_with_no_inputs_builds_nothing(mod, env):
    out = run_build(mod, env, {}, findings=[finding("deadlock-a", "deadlock")])
    assert out["status"] == "empty" and out["continue"] is False and out["requests"] == [], out
    assert out["no_request"] == [{"finding_id": "deadlock-a", "reason": NOT_REGRESSION}], out["no_request"]
    assert not env.reports.exists()


def parameterized_payload(mod, env, text, values, names=("first",)):
    check = passed_check(*names)
    if "dbo.Posts" not in text:
        # an original that reads no object has none for a variant to read (#390), and a read that it does not name is refused (#386)
        for variant in check["variants"]:
            variant["variant_sql"] = f"SELECT 1 /* {variant['variant_name']} */"
    out = run_build(mod, env, {FID: check}, findings=[finding(rows=[row(query_text=text, compiled_parameters=values)])])
    return out["requests"][0]["request"]["action"]["payload"]


def case_a_parameterized_query_is_tested_through_sp_executesql_with_its_compiled_values(mod, env):
    # An int and a string that holds a quote: the original variant is the exact batch, asserted whole (#347).
    text = "(@p1 int,@p2 nvarchar(40))SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Title = @p2"
    payload = parameterized_payload(mod, env, text, {"@p1": "(5)", "@p2": "N'O''Brien'"}, ("first", "second"))
    assert [v["variant_sql"] for v in payload["variants"]] == [
        "EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Title = @p2', "
        "N'@p1 int,@p2 nvarchar(40)', @p1 = 5, @p2 = N'O''Brien';",
        "EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p /* first */', N'@p1 int,@p2 nvarchar(40)', @p1 = 5, @p2 = N'O''Brien';",
        "EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p /* second */', N'@p1 int,@p2 nvarchar(40)', @p1 = 5, @p2 = N'O''Brien';"], payload
    assert [v["variant_name"] for v in payload["variants"]] == ["original", "first", "second"], payload
    # The values and the list stay in the payload as they were, so the approver sees them and the hash covers them.
    assert payload["parameters"] == [{"name": "@p1", "value": "(5)"}, {"name": "@p2", "value": "N'O''Brien'"}], payload
    # The split refuses a list with a quote, so the doubling of the list is shown on the helper itself.
    head, tail = mod.wrapper_ends({"parameters": "@p nvarchar(5) = 'a'"}, {"parameters": [{"name": "@p", "value": "(1)"}]})
    assert tail == "', N'@p nvarchar(5) = ''a''', @p = 1;", tail


def case_a_body_and_a_string_value_that_hold_quotes_get_each_quote_doubled(mod, env):
    text = "(@p1 nvarchar(40))SELECT p.Id FROM dbo.Posts AS p WHERE p.Tags = N'<sql>' AND p.Title = @p1"
    payload = parameterized_payload(mod, env, text, {"@p1": "N'a''b''''c'''"})
    assert payload["variants"][0]["variant_sql"] == (
        "EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p WHERE p.Tags = N''<sql>'' AND p.Title = @p1', "
        "N'@p1 nvarchar(40)', @p1 = N'a''b''''c''';"), payload
    # A variant body that holds a quote, as the agent writes it, is doubled the same way. The first request is not reused here.
    shutil.rmtree(env.reports)
    out = run_build(mod, env, {FID: {**passed_check("q"), "variants": [{"variant_name": "q", "why": "Test text.",
                                                                       "variant_sql": "SELECT 'x' AS c, p.Id FROM dbo.Posts AS p WHERE p.Title = @p1 AND p.Tags <> ''"}]}},
                    findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "N'z'"})])])
    assert out["requests"][0]["request"]["action"]["payload"]["variants"][1]["variant_sql"] == (
        "EXECUTE sys.sp_executesql N'SELECT ''x'' AS c, p.Id FROM dbo.Posts AS p WHERE p.Title = @p1 AND p.Tags <> ''''', "
        "N'@p1 nvarchar(40)', @p1 = N'z';"), out


def case_the_wrapper_writes_the_parameters_in_the_order_of_the_query(mod, env):
    text = "(@b int,@a varchar(10))SELECT p.Id FROM dbo.Posts AS p WHERE p.Score = @b AND p.Title = @a"
    payload = parameterized_payload(mod, env, text, {"@a": "'x'", "@b": "(2)"})
    assert payload["variants"][0]["variant_sql"] == (
        "EXECUTE sys.sp_executesql N'SELECT p.Id FROM dbo.Posts AS p WHERE p.Score = @b AND p.Title = @a', "
        "N'@b int,@a varchar(10)', @b = 2, @a = 'x';"), payload


def case_a_query_with_no_parameter_list_is_tested_as_it_is(mod, env):
    out = run_build(mod, env, {FID: passed_check("first")})
    payload = out["requests"][0]["request"]["action"]["payload"]
    assert [v["variant_sql"] for v in payload["variants"]] == [SQL, "SELECT p.Id FROM dbo.Posts AS p /* first */"] and "parameters" not in payload, payload


def case_compiled_values_that_the_query_does_not_name_are_not_in_the_action(mod, env):
    text = "(@p1 int)SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1"
    out = run_build(mod, env, {FID: passed_check("first")},
                    findings=[finding(rows=[row(query_text=text, compiled_parameters={"@p1": "(5)", "@extra": "(9)"})])])
    assert out["requests"][0]["request"]["action"]["payload"]["parameters"] == [{"name": "@p1", "value": "(5)"}], out


def case_an_investigation_that_was_only_partly_checked_gets_no_request(mod, env):
    entry = inv_entry()
    entry["investigation"]["status"] = "unavailable"
    one_reason(mod, env, "the investigation was only partly checked: status unavailable", status="unavailable", invs=[entry])
    entry["investigation"]["status"] = None
    one_reason(mod, env, "the investigation was only partly checked: status None", status="error", invs=[entry])


def case_a_finding_with_no_text_id_is_an_error_in_prepare_and_in_build(mod, env):
    # Malformed input from the wiring is an error that names the finding, and no request is made for the others (issue 96).
    findings = [finding(), {"kind": "cpu_regression"}, "text", finding(5)]
    out = mod.prepare(prepare_input(findings, invs=[inv_entry()]), env.config)
    expected = ["finding 2 has no text id", "finding 3 has no text id", "finding 4 has no text id"]
    assert (out["status"], out["continue"], out["messages"], out["variants_inputs"]) == ("error", False, expected, []), out
    built = run_build(mod, env, {FID: passed_check("x")}, findings=findings, invs=[inv_entry()])
    assert built == {"status": "error", "continue": False, "messages": expected}, built
    assert not env.reports.exists(), "a run with malformed input wrote a file"
    # The first finding with no id is refused too, not only the ones after a good one.
    first_bad = [{"kind": "cpu_regression"}, finding()]
    out = mod.prepare(prepare_input(first_bad, invs=[inv_entry()]), env.config)
    assert (out["status"], out["continue"], out["messages"], out["variants_inputs"]) == ("error", False, ["finding 1 has no text id"], []), out


def case_an_investigation_that_names_no_finding_is_an_error_in_prepare_and_in_build(mod, env):
    # An investigation that could not run, for a finding that is not there, must not read as a quiet night (issue 96).
    bad = {"status": "error", "continue": False}
    entry = {"finding_id": FID, "investigation": inv_entry()["investigation"], "number_check": {"status": "ok", "continue": True}}
    other = {"finding_id": "no-such-finding", "investigation": bad, "number_check": bad}
    unknown = 'which is not the id of a finding'
    cases = [("the bad entry first", [other, entry], [f'investigation 1 names finding_id "no-such-finding", {unknown}']),
             ("an id in another letter case", [entry, {"finding_id": FID.upper(), "investigation": bad}],
              [f'investigation 2 names finding_id "{FID.upper()}", {unknown}']),
             ("an id with a space at the end", [entry, {"finding_id": FID + " ", "investigation": bad}],
              [f'investigation 2 names finding_id "{FID} ", {unknown}']),
             ("an id with a space at the start", [entry, {"finding_id": " " + FID, "investigation": bad}],
              [f'investigation 2 names finding_id " {FID}", {unknown}']),
             ("a finding_id that is no finding's", [entry, other], [f'investigation 2 names finding_id "no-such-finding", {unknown}']),
             ("no finding_id", [entry, {"investigation": bad}], ["investigation 2 has no text finding_id"]),
             ("a null finding_id", [entry, {"finding_id": None, "investigation": bad}], ["investigation 2 has no text finding_id"]),
             ("a finding_id that is a number", [entry, {"finding_id": 7, "investigation": bad}], ["investigation 2 has no text finding_id"]),
             ("an entry that is no object", [entry, "x", other], ["investigation 2 is not an object",
                                                                   f'investigation 3 names finding_id "no-such-finding", {unknown}']),
             ("a long finding_id", [entry, {"finding_id": "x" * 100, "investigation": bad}],
              [f'investigation 2 names finding_id "{"x" * 60}", {unknown}'])]
    for name, invs, expected in cases:
        out = mod.prepare(prepare_input(invs=invs), env.config)
        assert (out["status"], out["continue"], out["messages"], out["variants_inputs"]) == ("error", False, expected, []), (name, out)
        built = run_build(mod, env, {FID: passed_check("x")}, invs=invs)
        assert built == {"status": "error", "continue": False, "messages": expected}, (name, built)
    assert not env.reports.exists(), "a run with malformed input wrote a file"
    # An investigation for each finding is well formed, and a finding with no investigation is too.
    assert mod.prepare(prepare_input(invs=[entry]), env.config)["status"] == "ok"
    assert mod.prepare(prepare_input(invs=[]), env.config)["status"] == "empty"


def case_a_night_where_each_check_failed_is_not_a_quiet_night(mod, env):
    # The status is the worst word of the checks that could not run, as build_findings gives it. Continue follows the inputs.
    words = {"cpu_regression-a": "error", "cpu_regression-b": "unavailable"}
    invs = [inv_entry(f, number_check={"status": w, "continue": False}) for f, w in words.items()]
    out = mod.prepare(prepare_input(two_findings(), invs=invs), env.config)
    assert out["status"] == "error" and out["continue"] is False and out["variants_inputs"] == [], out
    checks = {f: {"status": w, "continue": False, "variants": [], "reasons": [], "messages": ["failed"]} for f, w in words.items()}
    out = run_build(mod, env, checks, findings=two_findings())
    assert out["status"] == "error" and out["continue"] is False and out["requests"] == [], out
    checks["cpu_regression-a"] = {**checks["cpu_regression-a"], "status": "precondition"}
    assert run_build(mod, env, checks, findings=two_findings())["status"] == "precondition"
    # A variants check with no status word of the contract could not run either, as for the investigation and the number check
    # (issue 127): a refusal of the runner, a missing, null, list or unknown word, and a word in another letter case or with spaces.
    good = passed_check("x")
    for value in ({"error": "the runner refused"}, {"continue": True}, {"status": None, "continue": True}, {"status": ["error"]},
                  {**good, "status": "OK"}, {**good, "status": "ok "}, {**good, "status": "fine"}):
        out = run_build(mod, env, {FID: value})
        assert out["status"] == "error" and out["continue"] is False and out["requests"] == [], (value, out)
        assert not env.reports.exists(), "a run with no request wrote a file"
    # One request and one check that could not run: continue is true and the status is the word.
    out = run_build(mod, env, {"cpu_regression-a": checks["cpu_regression-a"], "cpu_regression-b": passed_check("y")},
                    findings=two_findings())
    assert out["status"] == "precondition" and out["continue"] is True and len(out["requests"]) == 1, out
    # The check that could not run comes second, after a finding that already has its request: the word still counts (#132, plant 05).
    shutil.rmtree(env.reports, ignore_errors=True)
    out = run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": {"error": "the runner refused"}},
                    findings=two_findings())
    assert out["status"] == "error" and out["continue"] is True and len(out["requests"]) == 1, out
    # A check in the form of the runner's answer is unwrapped before its word is read (#132, field-2's N1 and N1b).
    shutil.rmtree(env.reports, ignore_errors=True)
    out = run_build(mod, env, {FID: {"exit_code": 0, "output": passed_check("x")}})
    assert out["status"] == "ok" and out["continue"] is True and len(out["requests"]) == 1, out
    shutil.rmtree(env.reports)
    out = run_build(mod, env, {FID: {"exit_code": 0, "output": {"status": "unavailable", "continue": False}}})
    assert out["status"] == "unavailable" and out["continue"] is False and out["requests"] == [], out


def case_a_run_key_that_is_not_the_key_of_the_window_is_refused(mod, env):
    other = "2026-01-16T06Z"
    message = f"run_key {other} is not the key of the window of the findings ({KEY})"
    no_window = "the findings hold no valid window, so run_key cannot be checked against it"
    bad_hour = {"start": "2026-01-14T19:00:00Z", "end": "2026-01-15T07:00:00Z"}
    for window, expected in ((WINDOW, message), (None, no_window), ({"start": "x"}, no_window), (bad_hour, no_window)):
        doc = prepare_input(key=other)
        if window is None:
            del doc["build"]["window"]
        else:
            doc["build"]["window"] = window
        for out in (mod.prepare(doc, env.config), mod.build({**doc, "variants_checks": {}, "resume_url": URL}, env.config)):
            assert out["status"] == "precondition" and out["messages"] == [expected], (window, out)


def case_each_passed_variant_must_pass_the_variants_check_again(mod, env):
    reason = "a passed variant does not pass the variants check again"
    again = ("variant 'a': the text is the original after comments, brackets, a last semicolon, white space and letter case "
             "are normalized")
    # The names of rule 30 are compared in the case that they are written in, so DBO.POSTS is not the dbo.Posts of the original (#386).
    unnamed = ("variant 'a': the text reads DBO.POSTS, an object that the original does not name, and a variant may read only the "
               "objects that the original names, so the check refuses it")
    # DBO.POSTS is no read of the dbo.Posts of the original either, so the source guard of #390 refuses the text as well.
    none = "variant 'a': the text reads none of the objects that the original reads, so its results cannot come from the data, and the check refuses it"
    cases = [(SQL.upper().replace(" ", "  "), "a", [again, unnamed, none]),
             ("SELECT p.Id FROM dbo.Posts AS p\nGO\nSELECT 2", "a", ["variant 'a': a line holds only GO, which ends the batch"]),
             ("USE master\nSELECT p.Id FROM dbo.Posts AS p", "a", ["variant 'a': the text holds USE, which changes the database"])]
    for text, name, expected in cases:
        check = passed_check(name)
        check["variants"][0]["variant_sql"] = text
        out = run_build(mod, env, {FID: check})
        assert out["status"] == "empty" and out["requests"] == [], out
        assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok", "reasons": expected}], out["no_request"]
    # One variant that fails again sinks the finding, and two names that differ only in letter case are one name.
    check = passed_check("a", "A")
    out = run_build(mod, env, {FID: check})
    assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok",
                                  "reasons": ["variant 'A': an earlier variant has the same name"]}], out["no_request"]
    assert not env.reports.exists()


def case_the_text_of_the_original_and_the_variants_reaches_the_approver_exactly(mod, env):
    original = "SELECT p.Id,\tp.Title \r\nFROM dbo.Posts AS p -- caf\u00e9 \r\nWHERE p.OwnerUserId = 22656  "
    check = passed_check("first")
    check["variants"][0]["variant_sql"] = "SELECT   p.Id\n  FROM dbo.Posts AS p -- one\n WHERE p.OwnerUserId = 22656 AND  1 = 1\t"
    out = run_build(mod, env, {FID: check}, findings=[finding(rows=[row(query_text=original)])])
    [item] = out["requests"]
    variants = item["request"]["action"]["payload"]["variants"]
    assert variants[0]["variant_sql"] == original and variants[1]["variant_sql"] == check["variants"][0]["variant_sql"], variants
    req = item["request"]
    rebuilt = approval_gate.shows_text(req["request_id"], req["action"], req["payload_hash"], mc_common.parse_time(req["expires_at"]))
    assert item["shows"] == rebuilt, item["shows"]
    doc = json.loads(Path(out["approval_file"]).read_bytes().decode("utf-8"))
    assert doc["requests"][0]["action"] == req["action"] and doc["requests"][0]["shows"] == rebuilt, doc


def case_a_request_that_the_gate_refuses_leaves_the_other_finding_its_request(mod, env):
    # A line separator (U+2028, category Zl) is in the original. A format character would be refused earlier, by the rules of the
    # variants check that also read the original (rule 19, #209), and no rule of that check reads a line separator.
    first, second = two_findings()
    first["data"]["regressions"][0]["query_text"] = SQL + " /* \u2028 */"
    out = run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}, findings=[first, second])
    assert [r["finding_id"] for r in out["requests"]] == ["cpu_regression-b"], out
    [refused] = out["no_request"]
    assert (refused["finding_id"], refused["reason"], refused["status"]) == ("cpu_regression-a", "approval-gate refused the request", "precondition"), refused
    assert refused["reasons"] == ["the action holds a control or format character, so the text shown could differ from the action"], refused
    assert out["messages"] == ["cpu_regression-a: no request. approval-gate refused the request"], out["messages"]


def first_build(mod, env, name="first", **more):
    out = run_build(mod, env, {FID: passed_check(name)}, **more)
    assert out["status"] == "ok", out
    return out


def case_a_rerun_with_other_variants_makes_the_same_request(mod, env):
    first = first_build(mod, env, "first")
    old_id = first["requests"][0]["request"]["request_id"]
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["status"] == "ok" and prep["continue"] is False and prep["variants_inputs"] == [], prep
    assert prep["reused"] == [{"finding_id": FID, "request_id": old_id}] and prep["sources"] == {} and prep["no_request"] == [], prep
    # The agent wrote other variants this time. The request is the stored one, made again with the new link and clock.
    second = run_build(mod, env, {FID: passed_check("second")}, resume_url="http://127.0.0.1:5678/webhook-waiting/5678",
                       now="2026-01-15T07:30:00Z")
    [item] = second["requests"]
    assert second["status"] == "ok" and item["reused"] is True and item["request"]["request_id"] == old_id, second
    assert item["request"]["action"] == first["requests"][0]["request"]["action"], item
    assert item["request"]["resume_url"].endswith("/5678") and item["request"]["expires_at"] == "2026-01-15T09:30:00Z", item
    doc = json.loads(Path(second["approval_file"]).read_text(encoding="utf-8"))
    assert [r["request_id"] for r in doc["requests"]] == [old_id] and doc["resume_url"].endswith("/5678"), doc
    assert sorted(p.name for p in env.reports.iterdir()) == APPROVAL_FILES
    assert second["no_request"] == [] and second["messages"] == [], second


def case_a_night_with_only_reused_requests_is_ok_and_does_not_continue(mod, env):
    # `continue` says whether the query-variants agent runs, and it has no input here, so the wiring branches on it alone (#60, PR 139).
    first = first_build(mod, env, "first")
    old_id = first["requests"][0]["request"]["request_id"]
    prep = mod.prepare(prepare_input(), env.config)
    assert (prep["status"], prep["continue"], prep["variants_inputs"]) == ("ok", False, []), prep
    assert prep["reused"] == [{"finding_id": FID, "request_id": old_id}], prep
    # build still reuses the request on that branch.
    out = run_build(mod, env, {})
    assert out["status"] == "ok" and [(r["finding_id"], r["reused"]) for r in out["requests"]] == [(FID, True)], out


def case_a_night_with_a_reused_request_and_a_new_input_continues(mod, env):
    run_build(mod, env, {"cpu_regression-a": passed_check("x")}, findings=two_findings())
    prep = mod.prepare(prepare_input(two_findings()), env.config)
    assert (prep["status"], prep["continue"]) == ("ok", True), prep
    assert [i["finding_id"] for i in prep["variants_inputs"]] == ["cpu_regression-b"], prep
    assert [r["finding_id"] for r in prep["reused"]] == ["cpu_regression-a"], prep


def case_a_rerun_makes_new_requests_beside_the_reused_one(mod, env):
    checks = {"cpu_regression-a": passed_check("x")}
    first = run_build(mod, env, checks, findings=two_findings())
    assert [r["finding_id"] for r in first["requests"]] == ["cpu_regression-a"], first
    out = run_build(mod, env, {"cpu_regression-a": passed_check("other"), "cpu_regression-b": passed_check("y")}, findings=two_findings())
    assert [(r["finding_id"], r["reused"]) for r in out["requests"]] == [("cpu_regression-a", True), ("cpu_regression-b", False)], out
    assert out["requests"][0]["request"]["request_id"] == first["requests"][0]["request"]["request_id"]
    doc = json.loads(Path(out["approval_file"]).read_text(encoding="utf-8"))
    assert [r["request_id"] for r in doc["requests"]] == [r["request"]["request_id"] for r in out["requests"]], doc
    assert sorted(p.name for p in env.reports.iterdir()) == APPROVAL_FILES, "the file is replaced, not moved aside"


def case_a_stored_request_that_does_not_match_this_run_is_not_reused(mod, env):
    reason = MISMATCH
    path = env.reports / f"{KEY}.approval.json"
    record = env.reports / f"{KEY}.approval-requests.json"
    mutations = {
        "kind": lambda a: a.update(kind="other_kind"),
        "target": lambda a: a.update(target="test-instance/Other"),
        "finding": lambda a: a["payload"].update(finding_id="cpu_regression-other"),
        "source server": lambda a: a["payload"]["source"].update(server="other-server"),
        "source query": lambda a: a["payload"]["source"].update(query_id=8),
        "source database": lambda a: a["payload"]["source"].update(database="OtherDb"),
        "copy": lambda a: a["payload"]["copy"].update(database="Other"),
        "original text": lambda a: a["payload"]["variants"][0].update(variant_sql=SQL + " "),
        "original name": lambda a: a["payload"]["variants"][0].update(variant_name="first"),
        "no variants": lambda a: a["payload"].update(variants=[]),
        "parameters": lambda a: a["payload"].update(parameters=[]),
    }
    for name, mutate in mutations.items():
        # A planned rerun moves both files out. Each mutation starts from a request of its own.
        path.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        first_build(mod, env)
        doc = json.loads(record.read_text(encoding="utf-8"))
        mutate(doc["requests"][0]["action"])
        record.write_text(json.dumps(doc), encoding="utf-8")
        prep = mod.prepare(prepare_input(), env.config)
        fid_entry = prep["no_request"]
        if name == "finding":
            # Stored under another finding id, so this finding has nothing stored and gets its input again.
            assert prep["variants_inputs"] and prep["reused"] == [], (name, prep)
            continue
        assert fid_entry == [{"finding_id": FID, "reason": reason}], (name, prep)
        assert prep["variants_inputs"] == [] and prep["reused"] == [] and prep["continue"] is False and prep["status"] == "empty", (name, prep)
        out = run_build(mod, env, {FID: passed_check("second")})
        assert out["status"] == "empty" and out["requests"] == [] and out["no_request"] == [{"finding_id": FID, "reason": reason}], (name, out)
        assert not path.exists() and (env.reports / f"{KEY}.approval.replaced.json").exists(), name


def record_message(env):
    path = env.reports / f"{KEY}.approval-requests.json"
    return f'the record {path} of the requests of this night is there and cannot be read as {{"requests": [...]}}, so it was left as it is and no request is made{HINT}'


def case_a_record_that_is_not_a_list_of_requests_is_a_precondition_and_is_left_as_it_is(mod, env):
    env.reports.mkdir()
    path = env.reports / f"{KEY}.approval-requests.json"
    message = record_message(env)
    # The last row is nested brackets with no end: a precondition on every Python version, whichever error json.loads raises
    # for it (the case a_record_that_json_cannot_read_for_depth_is_a_precondition makes RecursionError certain).
    for text in ("not json", "", "[]", "5", '{"requests": 5}', '{"requests": {"a": 1}}', '{"run_key": "x"}', '{"requests": null}',
                 "[" * 100000):
        path.write_text(text, encoding="utf-8")
        for out in (mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})):
            assert out["status"] == "precondition" and out["continue"] is False and out["messages"] == [message], (text, out)
            assert not out.get("variants_inputs") and not out.get("requests") and not out.get("reused"), (text, out)
        assert path.read_text(encoding="utf-8") == text, text
        assert [p.name for p in env.reports.iterdir()] == [path.name], text
    # A folder where the record is: it is there and cannot be read, so it is not an empty record either.
    path.unlink()
    path.mkdir()
    for out in (mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})):
        assert out["status"] == "precondition" and out["messages"] == [message], out
    path.rmdir()
    # An entry that is not a request of this step is not a stored request: the finding gets its input.
    path.write_text('{"requests": [5, {"action": {"payload": 3}}, {"request_id": "x"}]}', encoding="utf-8")
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["status"] == "ok" and prep["reused"] == [] and [i["finding_id"] for i in prep["variants_inputs"]] == [FID], prep
    # A record that goes bad after a run keeps the earlier approval file out of the signer's reach, and stays as it is.
    path.unlink()
    first_build(mod, env)
    path.write_text("not json", encoding="utf-8")
    approval, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    out = run_build(mod, env, {FID: passed_check("x")})
    assert out["status"] == "precondition" and out["messages"] == [message, EARLIER.format(path=approval, aside=aside)], out
    assert path.read_text(encoding="utf-8") == "not json" and not approval.exists() and aside.exists()


def case_a_settings_file_and_a_stored_file_with_a_byte_order_mark_are_read(mod, env):
    # An editor on Windows saves JSON with a byte order mark: both files are read with utf-8-sig (#56).
    env.settings_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(SETTINGS).encode("utf-8"))
    out = mod.prepare(prepare_input(), env.config)
    assert out["status"] == "ok" and [i["finding_id"] for i in out["variants_inputs"]] == [FID] and out["messages"] == [], out
    first_build(mod, env)
    path = env.reports / f"{KEY}.approval-requests.json"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["variants_inputs"] == [] and [r["finding_id"] for r in prep["reused"]] == [FID] and prep["messages"] == [], prep


PARAMETERIZED = "(@p1 int,@p2 nvarchar(40))SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Title = N'x' AND p.Tags = @p2"
PARAMETERIZED_VALUES = {"@p1": "(5)", "@p2": "N'O''Brien'"}
PARAMETERIZED_FINDINGS = dict(findings=[finding(rows=[row(query_text=PARAMETERIZED, compiled_parameters=PARAMETERIZED_VALUES)])])


def case_a_parameterized_query_keeps_its_request_id_on_a_rerun(mod, env):
    # The variant holds quotes, so a stored body that is not given back with them undoubled is not the one that was wrapped.
    quoted_check = {**passed_check("q"), "variants": [{"variant_name": "q", "why": "Test text.", "variant_sql": "SELECT 'x' AS c FROM dbo.Posts AS p"}]}
    first = run_build(mod, env, {FID: quoted_check}, **PARAMETERIZED_FINDINGS)
    assert first["status"] == "ok", first
    prep = mod.prepare(prepare_input(**PARAMETERIZED_FINDINGS), env.config)
    assert prep["variants_inputs"] == [] and prep["no_request"] == [] and prep["status"] == "ok", prep
    assert prep["reused"] == [{"finding_id": FID, "request_id": first["requests"][0]["request"]["request_id"]}], prep
    again = run_build(mod, env, {}, **PARAMETERIZED_FINDINGS)
    assert [(r["request"]["request_id"], r["reused"]) for r in again["requests"]] == [(first["requests"][0]["request"]["request_id"], True)], again
    # A stored variant that is not the wrapper of this query's list and values around a body is not reused, with its own reason.
    record = env.reports / f"{KEY}.approval-requests.json"
    wrapped = first["requests"][0]["request"]["action"]["payload"]["variants"][1]["variant_sql"]
    assert "N'SELECT ''x'' AS c FROM dbo.Posts AS p'" in wrapped, wrapped
    # The last is the batch of the wrapper before the SET DATEFORMAT line was taken out (#347, field-1).
    for bad in ("SELECT 'x' AS c FROM dbo.Posts AS p", wrapped.replace("N'SELECT ''x''", "N'SELECT 'x''", 1), wrapped.replace("@p1 = 5", "@p1 = 6"),
                wrapped.replace("EXECUTE sys", "EXEC sys", 1), "SET DATEFORMAT ymd;\n" + wrapped):
        doc = json.loads(record.read_text(encoding="utf-8"))
        doc["requests"][0]["action"]["payload"]["variants"][1]["variant_sql"] = bad
        record.write_text(json.dumps(doc), encoding="utf-8")
        prep = mod.prepare(prepare_input(**PARAMETERIZED_FINDINGS), env.config)
        assert prep["variants_inputs"] == [] and prep["reused"] == [], (bad, prep)
        assert prep["no_request"] == [{"finding_id": FID, "reason": "a stored variant does not pass the variants check again" + HINT,
                                       "status": "precondition", "reasons": [
                                           "a stored variant is not the batch that wraps a body with this query's parameter list and "
                                           "compiled values"]}], (bad, prep["no_request"])
        doc["requests"][0]["action"]["payload"]["variants"][1]["variant_sql"] = wrapped
        record.write_text(json.dumps(doc), encoding="utf-8")
    # A body that the variants check refuses is refused when it comes back from the record, as for a query with no list.
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["requests"][0]["action"]["payload"]["variants"][1]["variant_sql"] = wrapped.replace("N'SELECT ''x'' AS c FROM dbo.Posts AS p'", "N'SELECT 1 FROM dbo.Posts AS p WITH (NOLOCK)'")
    record.write_text(json.dumps(doc), encoding="utf-8")
    prep = mod.prepare(prepare_input(**PARAMETERIZED_FINDINGS), env.config)
    assert prep["reused"] == [] and prep["no_request"][0]["reason"] == "a stored variant does not pass the variants check again" + HINT, prep
    assert prep["no_request"][0]["status"] == "ok" and len(prep["no_request"][0]["reasons"]) == 1, prep


def case_a_stored_request_from_before_the_wrapper_is_not_reused(mod, env):
    # Before this change a parameterized query got no request at all, but a record written by hand or by a branch holds the plain
    # text as variant 1. It does not match the wrapped original, so it is refused with the reason of every other mismatch (#347).
    first = run_build(mod, env, {FID: passed_check("first")}, **PARAMETERIZED_FINDINGS)
    assert first["status"] == "ok", first
    record = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    current = doc["requests"][0]["action"]["payload"]["variants"][0]["variant_sql"]
    doc["requests"][0]["action"]["payload"]["variants"][0]["variant_sql"] = PARAMETERIZED
    record.write_text(json.dumps(doc), encoding="utf-8")
    prep = mod.prepare(prepare_input(**PARAMETERIZED_FINDINGS), env.config)
    assert prep["no_request"] == [{"finding_id": FID, "reason": MISMATCH}], prep
    assert prep["variants_inputs"] == [] and prep["reused"] == [] and prep["continue"] is False, prep
    # The batch of the wrapper before the SET DATEFORMAT line was taken out is not the original of this run either (#347, field-1).
    doc["requests"][0]["action"]["payload"]["variants"][0]["variant_sql"] = "SET DATEFORMAT ymd;\n" + current
    record.write_text(json.dumps(doc), encoding="utf-8")
    prep = mod.prepare(prepare_input(**PARAMETERIZED_FINDINGS), env.config)
    assert prep["no_request"] == [{"finding_id": FID, "reason": MISMATCH}], prep
    out = run_build(mod, env, {FID: passed_check("second")}, **PARAMETERIZED_FINDINGS)
    assert out["requests"] == [] and out["no_request"] == [{"finding_id": FID, "reason": MISMATCH}], out


def edited_stored_request(mod, mutate, names=("first", "second"), whole=False, entry=False):
    """The result of a rerun that finds the stored request of the first run edited by `mutate(variants)`, or by `mutate(action)`
    with `whole`, or by `mutate(the entry of the record)` with `entry`. The edit is made in the record of the requests, which is
    what a rerun reads. `prepare` is run on the edited record first and must agree with `build` (#67)."""
    env = Env()
    try:
        first = run_build(mod, env, {FID: passed_check(*names)})
        assert first["status"] == "ok", first
        path, record = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval-requests.json"
        doc = json.loads(record.read_text(encoding="utf-8"))
        item = doc["requests"][0]
        mutate(item if entry else item["action"] if whole else item["action"]["payload"]["variants"])
        record.write_text(json.dumps(doc), encoding="utf-8")
        text = record.read_text(encoding="utf-8")
        prep = mod.prepare(prepare_input(), env.config)
        out = run_build(mod, env, {FID: passed_check("third")})
        assert prep["no_request"] == out["no_request"], (prep, out)
        assert [r["finding_id"] for r in prep["reused"]] == [r["finding_id"] for r in out["requests"] if r["reused"]], (prep, out)
        assert prep["continue"] is bool(prep["variants_inputs"]) and prep["status"] == out["status"], (prep, out)  # a reused request is no input
        if not out["requests"]:
            assert record.read_text(encoding="utf-8") == text, "a run with no request changed the record"
        aside = env.reports / f"{KEY}.approval.replaced.json"
        return out, EARLIER.format(path=path, aside=aside), sorted(p.name for p in env.reports.iterdir())
    finally:
        env.close()


def case_a_stored_request_with_an_edited_variant_is_not_reused(mod, env):
    reason = "a stored variant does not pass the variants check again" + HINT
    go = {"variant_sql": "SELECT p.Id FROM dbo.Posts AS p\nGO\nSELECT 2"}
    cases = {
        # Probe Q7d of the review: a GO line and the name Original, in the file on disk.
        "a GO line and the name Original": (lambda v: v[1].update(variant_name="Original", **go), "ok",
                                            ["variant 'Original': a line holds only GO, which ends the batch",
                                             "variant 'Original': the name is 'original', which labels the original text, "
                                             "so a variant may not carry it"]),
        "a GO line": (lambda v: v[1].update(**go), "ok", ["variant 'first': a line holds only GO, which ends the batch"]),
        "a USE statement": (lambda v: v[2].update(variant_sql="USE master\nSELECT p.Id FROM dbo.Posts AS p"), "ok",
                            ["variant 'second': the text holds USE, which changes the database"]),
        "the original text": (lambda v: v[1].update(variant_sql=SQL.lower()), "ok",
                              ["variant 'first': the text is the original after comments, brackets, a last semicolon, "
                               "white space and letter case are normalized",
                               "variant 'first': the text reads dbo.posts, an object that the original does not name, and a variant "
                               "may read only the objects that the original names, so the check refuses it",
                               "variant 'first': the text reads none of the objects that the original reads, so its results cannot come "
                               "from the data, and the check refuses it"]),
        "two names that are one": (lambda v: v[2].update(variant_name=" FIRST"), "ok",
                                   ["variant ' FIRST': an earlier variant has the same name"]),
        "a text that is no text": (lambda v: v[1].update(variant_sql=5), "precondition",
                                   ["the stored variants are not objects with variant_name and variant_sql as text"]),
        "a variant that is no object": (lambda v: v.__setitem__(2, "x"), "precondition",
                                        ["the stored variants are not objects with variant_name and variant_sql"]),
        "no variant besides the original": (lambda v: v.__delitem__(slice(1, None)), "ok", None),
    }
    for name, (mutate, status, reasons) in cases.items():
        out, aside_message, files = edited_stored_request(mod, mutate)
        [entry] = out["no_request"]
        assert (entry["finding_id"], entry["reason"], entry["status"]) == (FID, reason, status), (name, entry)
        if reasons is not None:
            assert entry["reasons"] == reasons, (name, entry)
        assert out["status"] == "empty" and out["continue"] is False and out["requests"] == [] and "approval_file" not in out, (name, out)
        assert out["messages"] == [aside_message], (name, out["messages"])
        assert files == [f"{KEY}.approval-requests.json", f"{KEY}.approval.replaced.json"], (name, files)
    # One refused variant of two refuses the finding, and the name rules of the check hold for a stored variant that the check passes.
    out, _, _ = edited_stored_request(mod, lambda v: v[2].update(**go))
    assert [e["reasons"] for e in out["no_request"]] == [["variant 'second': a line holds only GO, which ends the batch"]], out
    # The name rules of the variants check hold for each stored variant, not for the first one only (field-1's plant P18 of PR 58).
    for at in (1, 2):
        out, _, _ = edited_stored_request(mod, lambda v: v[at].update(variant_name="original"))
        assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok", "reasons": [
            "variant 'original': the name is 'original', which labels the original text, so a variant may not carry it"]}], (at, out)
        for name in ("\u043eriginal", "\uff4f\uff52\uff49\uff47\uff49\uff4e\uff41\uff4c"):
            out, _, _ = edited_stored_request(mod, lambda v: v[at].update(variant_name=name))
            assert out["no_request"] == [{"finding_id": FID, "reason": reason, "status": "ok", "reasons": [
                f"variant '{name}': the name holds a character that is not ASCII, which can look like another letter, so a variant "
                "name must be ASCII"]}], (at, name, out)
    # The stored action is made again from its variants and reused only when it is the same (field-2's probe of #57):
    # `runs` set to 99 and a key that this step never writes.
    same = "the stored request is not the action that this run makes from its variants" + HINT
    for what, edit in (("an unknown key", lambda a: a["payload"].update(note="x")),
                       ("an unknown key of the action", lambda a: a.update(note="x")),
                       ("a variant id", lambda a: a["payload"]["variants"][2].update(variant_id=7))):
        out, _, _ = edited_stored_request(mod, edit, whole=True)
        assert out["no_request"] == [{"finding_id": FID, "reason": same}], (what, out)
    out, _, _ = edited_stored_request(mod, lambda a: a["payload"].update(runs=99), whole=True)
    assert out["no_request"] == [{"finding_id": FID, "reason": "the stored request has runs 99 and fix_test.runs is now 3, "
                                                               "so it is not the action that this run makes" + HINT}], out
    # A request of the file that was not edited is reused as it is.
    out, _, files = edited_stored_request(mod, lambda v: None)
    assert [r["reused"] for r in out["requests"]] == [True] and out["no_request"] == [] and files == APPROVAL_FILES, out
    # Another finding of the same run keeps its reused request.
    checks = {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}
    first = run_build(mod, env, checks, findings=two_findings())
    path = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for request in doc["requests"]:
        if request["action"]["payload"]["finding_id"] == "cpu_regression-a":
            request["action"]["payload"]["variants"][1].update(**go)
    path.write_text(json.dumps(doc), encoding="utf-8")
    out = run_build(mod, env, checks, findings=two_findings())
    assert [(r["finding_id"], r["reused"]) for r in out["requests"]] == [("cpu_regression-b", True)], out
    assert [e["finding_id"] for e in out["no_request"]] == ["cpu_regression-a"], out["no_request"]
    assert first["status"] == "ok"


def case_a_run_with_a_bad_input_moves_the_earlier_file_aside(mod, env):
    path, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    run_build(mod, env, {FID: passed_check("x")})
    out = run_build(mod, env, {FID: passed_check("x")}, resume_url=" ")
    assert out["status"] == "precondition" and not path.exists() and aside.exists(), out
    assert out["messages"] == ["resume_url is required", EARLIER.format(path=path, aside=aside)], out["messages"]


def case_a_bad_run_key_moves_no_file(mod, env):
    env.reports.mkdir()
    other = env.reports / f"{KEY}x.approval.json"
    other.write_text("{}", encoding="utf-8")
    out = run_build(mod, env, {FID: passed_check("x")}, run_key=KEY + "x")
    assert out["status"] == "precondition" and other.exists(), out


def case_a_file_that_cannot_be_written_moves_the_earlier_file_aside(mod, env):
    path, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    run_build(mod, env, {FID: passed_check("x")})
    real = mod.write_atomic

    def fails(target, text):
        raise PermissionError("test")

    mod.write_atomic = fails
    try:
        out = run_build(mod, env, {FID: passed_check("y")})
    finally:
        mod.write_atomic = real
    assert out["status"] == "error" and not path.exists() and aside.exists(), out


def case_a_stored_entry_with_no_request_id_is_not_a_stored_request(mod, env):
    first_build(mod, env)
    path = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["requests"][0]["request_id"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["reused"] == [] and [i["finding_id"] for i in prep["variants_inputs"]] == [FID], prep


def case_a_rerun_after_a_run_with_no_request_for_the_finding_keeps_its_request_id(mod, env):
    first = run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}, findings=two_findings())
    failed = [inv_entry("cpu_regression-a", number_check={"status": "error", "continue": False}), inv_entry("cpu_regression-b")]
    second = run_build(mod, env, {}, findings=two_findings(), invs=failed)
    # The run in between wrote an approval file with the request of b alone.
    assert [r["finding_id"] for r in second["requests"]] == ["cpu_regression-b"], second
    third = run_build(mod, env, {"cpu_regression-a": passed_check("other")}, findings=two_findings())
    ids = {r["finding_id"]: r["request"]["request_id"] for r in third["requests"]}
    assert ids == {r["finding_id"]: r["request"]["request_id"] for r in first["requests"]}, third
    assert [r["reused"] for r in third["requests"]] == [True, True], third
    # A run with no request at all moves the approval file aside, and the record stays.
    run_build(mod, env, {}, findings=two_findings(), invs=[inv_entry("cpu_regression-a", number_check={"status": "error", "continue": False}),
                                                          inv_entry("cpu_regression-b", number_check={"status": "error", "continue": False})])
    fourth = run_build(mod, env, {}, findings=two_findings())
    assert {r["finding_id"]: r["request"]["request_id"] for r in fourth["requests"]} == ids, fourth


def case_two_investigations_for_one_finding_give_no_request(mod, env):
    reason = "more than one investigation is for this finding, so which one is its write-up is not known"
    bad = inv_entry(number_check={"status": "ok", "continue": False})
    for invs in ([inv_entry(), bad], [bad, inv_entry()], [inv_entry(), inv_entry()]):
        one_reason(mod, env, reason, invs=invs)
    # One investigation for each of two findings is not that.
    out = mod.prepare(prepare_input(findings=two_findings()), env.config)
    assert [i["finding_id"] for i in out["variants_inputs"]] == ["cpu_regression-a", "cpu_regression-b"], out


def case_an_investigation_that_could_not_run_is_not_a_quiet_night(mod, env):
    for word in ("error", "precondition", "unavailable", "not_collected"):
        inv = {"status": word, "continue": False, "tool_data_truncated": False}
        out = mod.prepare(prepare_input(invs=[{"finding_id": FID, "investigation": inv, "number_check": {"status": "ok", "continue": True}}]),
                          env.config)
        assert out["no_request"] == [{"finding_id": FID, "reason": "the investigation gave no write-up"}], (word, out)
        assert out["status"] == word and out["continue"] is False, (word, out)
    # A partly checked write-up (unavailable with continue true) counts the same.
    entry = inv_entry()
    entry["investigation"]["status"] = "unavailable"
    out = mod.prepare(prepare_input(invs=[entry]), env.config)
    assert out["status"] == "unavailable" and out["continue"] is False, out
    # An investigation that is missing is a quiet night, as before.
    out = mod.prepare(prepare_input(invs=[]), env.config)
    assert out["status"] == "empty", out
    # Two investigations for one finding give no request, and their words count as one investigation's do (#67, field-2 J).
    def inv_of(word):
        return {"finding_id": FID, "investigation": {"status": word, "continue": False, "tool_data_truncated": False}}
    duplicate = "more than one investigation is for this finding, so which one is its write-up is not known"
    for words, expected in ((("error", "error"), "error"), (("ok", "error"), "error"), (("error", "precondition"), "precondition"),
                            (("ok", "ok"), "empty")):
        out = mod.prepare(prepare_input(invs=[inv_of(w) for w in words]), env.config)
        assert out["no_request"] == [{"finding_id": FID, "reason": duplicate}], (words, out)
        assert out["status"] == expected and out["continue"] is False, (words, out)


def case_a_stored_request_that_is_not_the_request_of_its_action_is_not_reused(mod, env):
    # Edits that the variants check and the compare of the action both pass: `True == 1` and `2.0 == 2` in Python, and a variant
    # text that is as good as the agent's own (field-1's probes of PR 58). The hash of the stored action tells.
    by_hand_sql = "SELECT p.Id FROM dbo.Posts AS p /* edited by hand */"
    edits = {
        "a variant text that is as good as the agent's": (lambda a: a["payload"]["variants"][1].update(variant_sql=by_hand_sql), True),
        "a variant_id that is true": (lambda a: a["payload"]["variants"][0].update(variant_id=True), True),
        "a variant_id that is 2.0": (lambda a: a["payload"]["variants"][1].update(variant_id=2.0), True),
        "a query_id that is 7.0": (lambda a: a["payload"]["source"].update(query_id=7.0), True),
        "runs that is 3.0": (lambda a: a["payload"].update(runs=3.0), True),
    }
    for what, (edit, whole) in edits.items():
        out, _, _ = edited_stored_request(mod, edit, whole=whole)
        assert out["no_request"] == [{"finding_id": FID, "reason": HASH_OR_ID}], (what, out)
        assert out["status"] == "empty" and out["requests"] == [] and "approval_file" not in out, (what, out)

    def by_hand(item):
        # A record that a person wrote: an action from make_action, its hash, and an ID that is not the one of the action.
        action = mod.make_action(FID, {"original_sql": SQL}, {"server": "test-server-1", "database": "SourceDb", "query_id": 7},
                                 [{"variant_name": "by hand", "variant_sql": "SELECT p.Id FROM dbo.Posts AS p /* by hand */"}], SETTINGS, CONFIG)
        item.update(action=action, payload_hash=approval_gate.payload_hash(action), request_id="0000000000000000")

    def of_another_night(item):
        # The ID that the same action has under the key of the night before: a record that was copied or renamed.
        item["request_id"] = approval_gate.request_id_for("2026-01-14T06Z", item["payload_hash"])

    def no_hash(item):
        del item["payload_hash"]

    for what, edit in (("a record written by hand", by_hand), ("a record of another night", of_another_night),
                       ("an entry with no payload_hash", no_hash),
                       ("a payload_hash that is not the hash of the action", lambda item: item.update(payload_hash="0" * 64))):
        out, _, _ = edited_stored_request(mod, edit, entry=True)
        assert out["no_request"] == [{"finding_id": FID, "reason": HASH_OR_ID}], (what, out)
        assert out["status"] == "empty" and out["requests"] == [], (what, out)
    # The record that this step wrote is reused with the ID that prepare gave, and so is a stored request that is not edited.
    out, _, files = edited_stored_request(mod, lambda item: None, entry=True)
    assert [r["reused"] for r in out["requests"]] == [True] and files == APPROVAL_FILES, out


def case_a_changed_runs_setting_gets_its_own_reason(mod, env):
    first = first_build(mod, env)
    env.config["fix_test"]["runs"] = 5
    reason = "the stored request has runs 3 and fix_test.runs is now 5, so it is not the action that this run makes" + HINT
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["no_request"] == [{"finding_id": FID, "reason": reason}] and prep["reused"] == [], prep
    assert prep["status"] == "empty" and prep["continue"] is False and prep["messages"] == [f"{FID}: no request. {reason}"], prep
    out = run_build(mod, env, {FID: passed_check("again")})
    assert out["no_request"] == prep["no_request"] and out["requests"] == [], out
    assert first["status"] == "ok"
    # A stored runs that is no whole number is not printed: the file is edited by hand (field-1, #67).
    generic = "the stored request is not the action that this run makes from its variants" + HINT
    for what in ("9" * 50, True, 3.5, None, [3]):
        out, _, _ = edited_stored_request(mod, lambda a: a["payload"].update(runs=what), whole=True)
        assert out["no_request"] == [{"finding_id": FID, "reason": generic}], (what, out)


def case_a_made_id_that_is_not_the_stored_id_gives_no_request(mod, env):
    # prepare gives the stored ID. A request that the gate makes with another ID would put a second claim to the fix test.
    first_build(mod, env)
    real = mod.approval_gate.request

    def other_id(document):
        out = real(document)
        out["request"] = {**out["request"], "request_id": "f" * 16}
        return out

    mod.approval_gate.request = other_id
    try:
        out = run_build(mod, env, {FID: passed_check("again")})
    finally:
        mod.approval_gate.request = real
    assert out["no_request"] == [{"finding_id": FID, "reason": "the stored request ID is not the ID of its action" + HINT}], out
    assert out["status"] == "empty" and out["requests"] == [] and "approval_file" not in out, out


def case_a_request_keeps_its_id_when_only_the_approval_file_cannot_be_written(mod, env):
    # field-1's probe: the record is written first, so a write that fails for the approval file alone leaves the ID in it (#67).
    record = env.reports / f"{KEY}.approval-requests.json"
    real = mod.write_atomic

    def approval_file_fails(target, text):
        if target.name.endswith(".approval.json"):
            raise PermissionError("test")
        return real(target, text)

    mod.write_atomic = approval_file_fails
    try:
        out = run_build(mod, env, {FID: passed_check("first")})
    finally:
        mod.write_atomic = real
    assert out["status"] == "error" and out["requests"] == [], out
    assert record.exists(), "the record of a request that was made is not kept when the approval file fails"
    [stored] = json.loads(record.read_text(encoding="utf-8"))["requests"]
    again = run_build(mod, env, {FID: passed_check("other")})
    assert [(r["reused"], r["request"]["request_id"]) for r in again["requests"]] == [(True, stored["request_id"])], again


def case_a_rerun_with_the_same_input_leaves_the_record_as_it_is(mod, env):
    record = env.reports / f"{KEY}.approval-requests.json"
    first_build(mod, env)
    text = record.read_bytes()
    first_build(mod, env)
    run_build(mod, env, {FID: passed_check("other")}, resume_url="http://127.0.0.1:5678/webhook-waiting/5678")
    assert record.read_bytes() == text, "a rerun changed the record"


def case_the_record_is_written_before_the_approval_file(mod, env):
    path, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    first_build(mod, env)
    old = path.read_text(encoding="utf-8")
    real = mod.write_atomic

    def record_fails(target, text):
        if target.name.endswith(".approval-requests.json"):
            raise PermissionError("test")
        return real(target, text)

    mod.write_atomic = record_fails
    try:
        out = run_build(mod, env, {FID: passed_check("first")}, resume_url="http://127.0.0.1:5678/webhook-waiting/5678")
    finally:
        mod.write_atomic = real
    assert out["status"] == "error" and not path.exists(), out
    assert aside.read_text(encoding="utf-8") == old, "the approval file of this run was written before its record"


def case_two_runs_in_a_row_with_no_request_for_a_finding_keep_its_request_id(mod, env):
    def ids(out):
        return {r["finding_id"]: r["request"]["request_id"] for r in out["requests"]}
    first = run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}, findings=two_findings())
    failed = [inv_entry("cpu_regression-a", number_check={"status": "error", "continue": False}), inv_entry("cpu_regression-b")]
    for _ in range(2):
        run_build(mod, env, {}, findings=two_findings(), invs=failed)
    last = run_build(mod, env, {"cpu_regression-a": passed_check("other")}, findings=two_findings())
    assert ids(last) == ids(first), last


def case_a_relative_report_dir_is_under_the_engine_folder(mod, env):
    first_build(mod, env)
    # The engine folder is the test folder and the working folder is another one beside the reports, whatever the depth of the
    # checkout and the drive of the temporary folder (field-1, #67).
    here, engine = os.getcwd(), mod.mc.HERE
    elsewhere = env.dir / "elsewhere"
    elsewhere.mkdir()
    mod.mc.HERE = env.dir
    os.chdir(elsewhere)
    try:
        prep = mod.prepare(prepare_input(), {**env.config, "report_dir": "reports"})
    finally:
        os.chdir(here)
        mod.mc.HERE = engine
    assert [r["finding_id"] for r in prep["reused"]] == [FID], prep


def case_a_record_that_cannot_be_read_is_a_precondition(mod, env):
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    text = record.read_bytes()
    real = Path.read_text

    def no_right(self, *args, **kwargs):
        if self.name == record.name:
            raise PermissionError("test")
        return real(self, *args, **kwargs)

    Path.read_text = no_right
    try:
        outs = [mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})]
    finally:
        Path.read_text = real
    for out in outs:
        assert out["status"] == "precondition" and out["continue"] is False and not out.get("requests"), out
    assert record.read_bytes() == text, "a record that could not be read was changed"


def case_a_record_that_json_cannot_read_for_depth_is_a_precondition(mod, env):
    # json.loads raises RecursionError for a record of nested brackets on some Python versions (3.9) and JSONDecodeError on
    # others (3.14), so the case does not rely on the text: a double raises it for this record on every version (#67).
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    text = record.read_bytes()
    real = mod.json.loads
    raised = []

    def too_deep(source, *args, **kwargs):
        if isinstance(source, str) and source == text.decode("utf-8"):
            raised.append(source)
            raise RecursionError("test")
        return real(source, *args, **kwargs)

    mod.json.loads = too_deep
    try:
        outs = [mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})]
    finally:
        mod.json.loads = real
    assert len(raised) == 2, raised
    for out in outs:
        assert out["status"] == "precondition" and out["continue"] is False and not out.get("requests"), out
    assert record.read_bytes() == text, "a record that could not be read was changed"


def case_two_investigations_that_crashed_are_not_a_quiet_night(mod, env):
    crashed = {"finding_id": FID, "investigation": {"exit_code": 1, "stderr_tail": "test"}}
    out = mod.prepare(prepare_input(invs=[crashed, crashed]), env.config)
    assert out["status"] == "error" and out["continue"] is False, out
    # A crash that still gave an output is read as that output: the word is the output's, not the runner's.
    wrapped = {"finding_id": FID, "investigation": {"exit_code": 1, "output": {"status": "unavailable", "continue": False}}}
    out = mod.prepare(prepare_input(invs=[wrapped, wrapped]), env.config)
    assert out["status"] == "unavailable" and out["continue"] is False, out


def case_the_first_entry_of_a_finding_in_the_record_is_its_request(mod, env):
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    first_id = doc["requests"][0]["request_id"]
    doc["requests"].append({**doc["requests"][0], "request_id": "0" * 16})
    record.write_text(json.dumps(doc), encoding="utf-8")
    prep = mod.prepare(prepare_input(), env.config)
    assert prep["reused"] == [{"finding_id": FID, "request_id": first_id}], prep


def case_a_stored_request_with_no_runs_is_not_reused(mod, env):
    out, _, _ = edited_stored_request(mod, lambda a: a["payload"].pop("runs"), whole=True)
    reason = "the stored request is not the action that this run makes from its variants" + HINT
    assert out["no_request"] == [{"finding_id": FID, "reason": reason}], out


def case_a_stored_action_with_a_recomputed_hash_is_still_the_action_this_run_makes(mod, env):
    def careful(edit):
        def go(item):
            edit(item["action"])
            item["payload_hash"] = approval_gate.payload_hash(item["action"])
            item["request_id"] = approval_gate.request_id_for(KEY, item["payload_hash"])
        return go
    for what, edit in (("variant_id true", lambda a: a["payload"]["variants"][0].update(variant_id=True)),
                       ("query_id 7.0", lambda a: a["payload"]["source"].update(query_id=7.0)),
                       ("runs 3.0", lambda a: a["payload"].update(runs=3.0))):
        out, _, _ = edited_stored_request(mod, careful(edit), entry=True)
        assert out["no_request"] == [{"finding_id": FID, "reason": HASH_OR_ID}] and out["requests"] == [], (what, out)


def case_an_entry_that_is_not_a_request_of_this_step_stays_in_the_record(mod, env):
    env.reports.mkdir()
    record = env.reports / f"{KEY}.approval-requests.json"
    others = [{"note": "an entry of another step"}, {"request_id": "x"}, 5]
    record.write_text(json.dumps({"run_key": KEY, "requests": others}), encoding="utf-8")
    first_build(mod, env)
    kept = json.loads(record.read_text(encoding="utf-8"))["requests"]
    assert kept[:3] == others and len(kept) == 4, "the build dropped an entry of the record"


def case_findings_with_one_id_keep_the_word_of_their_investigation(mod, env):
    bad = {**inv_entry(), "investigation": {"status": "error", "continue": False}}
    out = mod.prepare(prepare_input(findings=[finding(), finding()], invs=[bad]), env.config)
    assert out["status"] == "error", out


def case_two_investigations_with_number_checks_that_could_not_run_are_not_a_quiet_night(mod, env):
    def inv_of(word):
        return {"finding_id": FID, "investigation": {"status": "ok", "continue": True, "tool_data_truncated": False},
                "number_check": {"status": word, "continue": False}}
    for words, expected in ((("error", "error"), "error"), (("ok", "error"), "error"), (("ok", "ok"), "empty")):
        out = mod.prepare(prepare_input(invs=[inv_of(w) for w in words]), env.config)
        assert out["status"] == expected and out["continue"] is False, (words, out)


def case_two_runs_in_a_row_with_no_request_leave_one_entry_for_each_finding(mod, env):
    run_build(mod, env, {"cpu_regression-a": passed_check("x"), "cpu_regression-b": passed_check("y")}, findings=two_findings())
    failed = [inv_entry("cpu_regression-a", number_check={"status": "error", "continue": False}), inv_entry("cpu_regression-b")]
    for _ in range(2):
        run_build(mod, env, {}, findings=two_findings(), invs=failed)
    run_build(mod, env, {"cpu_regression-a": passed_check("other")}, findings=two_findings())
    record = env.reports / f"{KEY}.approval-requests.json"
    assert len(json.loads(record.read_text(encoding="utf-8"))["requests"]) == 2, "a reused request was added to the record again"


def case_each_kind_of_entry_that_is_not_a_request_stays_in_the_record(mod, env):
    env.reports.mkdir()
    record = env.reports / f"{KEY}.approval-requests.json"
    other = {"action": {"payload": {"finding_id": "cpu_regression-other"}}, "request_id": "x"}
    others = [{"note": "an entry of another step"}, {"request_id": "x"}, 5,
              {"request_id": 5, "action": {"payload": {"finding_id": FID}}}, other, {**other, "request_id": "y"}]
    record.write_text(json.dumps({"run_key": KEY, "requests": others}), encoding="utf-8")
    first_build(mod, env)
    kept = json.loads(record.read_text(encoding="utf-8"))["requests"]
    assert kept[:len(others)] == others and len(kept) == len(others) + 1, "the build dropped an entry of the record"


def case_findings_with_one_id_keep_each_word_of_their_investigations(mod, env):
    bad = {**inv_entry(), "investigation": {"status": "error", "continue": False}}
    unavailable = {**inv_entry(), "investigation": {"status": "unavailable", "continue": False}}
    rows = (([unavailable], "unavailable"), ([inv_entry(number_check={"status": "error", "continue": False})], "error"),
            ([bad, inv_entry()], "error"))
    for invs, word in rows:
        out = mod.prepare(prepare_input(findings=[finding(), finding()], invs=invs), env.config)
        assert out["status"] == word, (invs, out)


def case_two_investigations_with_crashed_or_unavailable_number_checks_are_not_a_quiet_night(mod, env):
    def inv_of(check):
        return {"finding_id": FID, "investigation": {"status": "ok", "continue": True, "tool_data_truncated": False},
                "number_check": check}
    crashed = {"exit_code": 1, "stderr_tail": "test"}
    for checks, expected in (((crashed, crashed), "error"), (({"status": "unavailable", "continue": False}, None), "unavailable")):
        out = mod.prepare(prepare_input(invs=[inv_of(c) for c in checks]), env.config)
        assert out["status"] == expected and out["continue"] is False, (checks, out)


def case_a_record_that_cannot_be_written_back_is_a_precondition(mod, env):
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["requests"].append({"note": "\ud800"})  # written as the escape \ud800, which json reads back as text that is no UTF-8
    record.write_text(json.dumps(doc), encoding="utf-8")
    text = record.read_bytes()
    for out in (mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})):
        assert out["status"] == "precondition" and out["continue"] is False and out["messages"][:1] == [record_message(env)], out
    assert record.read_bytes() == text and not (env.reports / f"{KEY}.approval.json").exists()


def case_one_investigation_with_a_number_check_that_could_not_run_is_not_a_quiet_night(mod, env):
    # As with two investigations: the word counts with no write-up and with cut data too.
    for inv in ({"status": "ok", "continue": True, "tool_data_truncated": False}, {**inv_entry()["investigation"], "tool_data_truncated": True}):
        out = mod.prepare(prepare_input(invs=[{"finding_id": FID, "investigation": inv, "number_check": {"status": "error", "continue": False}}]),
                          env.config)
        assert out["status"] == "error" and out["continue"] is False, (inv, out)


def nested(levels, scalar=False):
    """A value with exactly `levels` levels of containers, an object inside a list inside an object and so on. The innermost is
    empty, or with `scalar` it holds a number (the scalar branch of nesting_depth, issue 96)."""
    value = {"n": 1} if scalar else {}
    for n in range(levels - 1):
        value = [value] if n % 2 == 0 else {"n": value}
    return value


def case_a_record_nested_more_than_100_levels_is_a_precondition_in_prepare_and_in_build(mod, env):
    # The limit is the same on every Python version and for both commands: json.dumps with indent recurses, so how deep it can
    # go depends on the version and on the stack already used, and build reaches it one call deeper than prepare (#86).
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    original = record.read_text(encoding="utf-8")
    # The entry sits under the object and the list of the record. It is last in the list and first (a depth read from one child of
    # each list would miss the other), and its deepest container is empty or holds a scalar (issues 96 and 101).
    for scalar in (False, True):
        for first in (False, True):
            for levels, word in ((98, "ok"), (99, "precondition")):
                doc = json.loads(original)
                doc["requests"].insert(0 if first else len(doc["requests"]), nested(levels, scalar))
                record.write_text(json.dumps(doc), encoding="utf-8")
                text = record.read_bytes()
                where = (levels, "scalar" if scalar else "empty", "first" if first else "last")
                outs = [mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})]
                for out in outs:
                    assert out["status"] == word and out["continue"] is (word == "ok" and bool(out.get("variants_inputs", out.get("requests")))), (where, out)
                    if word == "precondition":
                        assert out["messages"][:1] == [record_message(env)], (where, out)
                if word == "precondition":
                    assert record.read_bytes() == text, ("a record that could not be read was changed", where)
                else:
                    assert nested(levels, scalar) in json.loads(record.read_text(encoding="utf-8"))["requests"], ("the deep entry was dropped", where)
                record.write_text(original, encoding="utf-8")


def case_an_entry_that_the_write_cannot_give_back_for_depth_is_a_precondition(mod, env):
    # On 3.12 json.dumps with indent runs out of stack long before json.loads does. The depth differs by version, so a double
    # raises RecursionError where the indented json.dumps of the write would (field-2 of PR 69, #86).
    first_build(mod, env)
    record = env.reports / f"{KEY}.approval-requests.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    deep = {"note": "too deep to write"}
    doc["requests"].insert(0, deep)  # first of the list: the depth case puts its entry last, so a re-dump of part of the list fails here
    record.write_text(json.dumps(doc), encoding="utf-8")
    text = record.read_bytes()
    real = mod.json.dumps
    raised = []

    def too_deep(obj, *args, **kwargs):
        if kwargs.get("indent") is not None and isinstance(obj, dict) and deep in (obj.get("requests") or []):
            raised.append(obj)
            raise RecursionError("test")
        return real(obj, *args, **kwargs)

    mod.json.dumps = too_deep
    try:
        outs = [mod.prepare(prepare_input(), env.config), run_build(mod, env, {FID: passed_check("x")})]
    finally:
        mod.json.dumps = real
    assert len(raised) == 2, raised
    for out in outs:
        assert out["status"] == "precondition" and out["continue"] is False and out["messages"][:1] == [record_message(env)], out
    assert record.read_bytes() == text and not (env.reports / f"{KEY}.approval.json").exists()


def case_one_investigation_with_a_number_check_that_crashed_is_not_a_quiet_night(mod, env):
    # The runner's answer for a number check that crashed is read with step_output, with a write-up and with none (#86).
    crashed = {"exit_code": 1, "stderr_tail": "test"}
    for inv in (inv_entry()["investigation"], {"status": "ok", "continue": True, "tool_data_truncated": False}):
        out = mod.prepare(prepare_input(invs=[{"finding_id": FID, "investigation": inv, "number_check": crashed}]), env.config)
        assert out["status"] == "error" and out["continue"] is False, (inv, out)
    # An investigation that was unavailable and a number check that failed give the worse word, as two investigations do.
    unavailable = {"status": "unavailable", "continue": False}
    for number_check in ({"status": "error", "continue": False}, crashed):
        out = mod.prepare(prepare_input(invs=[{"finding_id": FID, "investigation": unavailable, "number_check": number_check}]), env.config)
        assert out["status"] == "error" and out["continue"] is False, (number_check, out)
    # No row here pins the read of an investigation that crashed with step_output: a crash has no status and reads as `error` with
    # or without it. The wrapped good outputs of a_step_output_with_no_known_status_word_is_an_error do pin it (issue 127).


def case_a_finding_that_is_not_a_cpu_regression_or_has_no_server_gives_the_same_word_for_one_investigation_and_for_two(mod, env):
    # The words of the investigation and of the number check are counted before the kind and server rules (#86).
    bad = {"status": "error", "continue": False}
    good = {"status": "ok", "continue": True}
    for other in (finding(kind="blocking"), finding(server=None), finding(server="  ")):
        for field in ("investigation", "number_check"):
            entry = {"finding_id": FID, "investigation": good, "number_check": good, field: bad}
            for invs in ([entry], [entry, entry]):
                out = mod.prepare(prepare_input(findings=[other], invs=invs), env.config)
                assert out["status"] == "error" and out["continue"] is False, (other, field, len(invs), out)
            # one id used by two findings
            out = mod.prepare(prepare_input(findings=[other, other], invs=[entry]), env.config)
            assert out["status"] == "error" and out["continue"] is False, (other, field, "two findings", out)
        quiet = {"finding_id": FID, "investigation": good, "number_check": good}
        out = mod.prepare(prepare_input(findings=[other], invs=[quiet]), env.config)
        assert out["status"] == "empty" and out["continue"] is False, (other, out)


def case_a_relative_settings_file_is_a_precondition_in_prepare_and_in_build(mod, env):
    # The same path and the same words as approval_decide: a relative path is read against the working folder of whoever
    # started the runner, so a file there must not make `build` read it (issue 60, item 5).
    (env.dir / "relative-settings.json").write_text(json.dumps(SETTINGS), encoding="utf-8")
    (env.dir / "x.json").write_text(json.dumps(SETTINGS), encoding="utf-8")
    expected = ["config.json fix_test.settings_file must be an absolute path, or start with ~"]
    here = os.getcwd()
    os.chdir(env.dir)
    try:
        # `~user` is another account's home folder, not this one's. A blank text is the working folder itself (issue 127).
        for text in ("relative-settings.json", "~user/x.json", "./x.json", "x.json", "", "   ", "~x.json"):
            config = copy.deepcopy(env.config)
            config["fix_test"]["settings_file"] = text
            prep = mod.prepare(prepare_input(), config)
            built = mod.build({**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, config)
            assert (prep["status"], prep["continue"], prep["messages"]) == ("precondition", False, expected), (text, prep)
            assert built == {"status": "precondition", "continue": False, "messages": expected}, (text, built)
    finally:
        os.chdir(here)
    assert not env.reports.exists(), "a refused run wrote a file"


def case_a_lone_surrogate_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build(mod, env):
    # #159 item 2: the same reason as approval_decide, given before the open, and without the character. Without the check the open
    # fails and the message is "missing or cannot be read" with the character in it.
    expected = ["config.json fix_test.settings_file holds a lone surrogate character, so the file cannot be opened"]
    for text in (str(env.settings_path) + chr(0xD800), str(env.dir) + chr(0xDFFF) + "x.json", str(env.dir / "x") + chr(0xDC80),
                 "~/" + chr(0xD83D) + ".json", "x" + chr(0xD800) + ".json"):
        config = copy.deepcopy(env.config)
        config["fix_test"]["settings_file"] = text
        prep = mod.prepare(prepare_input(), config)
        built = mod.build({**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, config)
        assert (prep["status"], prep["continue"], prep["messages"]) == ("precondition", False, expected), (ascii(text), prep)
        assert built == {"status": "precondition", "continue": False, "messages": expected}, (ascii(text), built)
    assert not env.reports.exists(), "a refused run wrote a file"


def case_a_nul_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build(mod, env):
    # #164 (field-2 finding 4): the same reason as approval_decide, given before the open and before the relative check, and without the
    # NUL. Without the check the open fails and the message is "missing or cannot be read" with the NUL in it.
    expected = ["config.json fix_test.settings_file holds a NUL character, so the file cannot be opened"]
    for text in (str(env.settings_path) + chr(0), str(env.settings_path) + chr(0xD800) + chr(0), str(env.dir) + chr(0) + "x.json", "~/" + chr(0) + ".json", "x" + chr(0) + ".json"):
        config = copy.deepcopy(env.config)
        config["fix_test"]["settings_file"] = text
        prep = mod.prepare(prepare_input(), config)
        built = mod.build({**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, config)
        assert (prep["status"], prep["continue"], prep["messages"]) == ("precondition", False, expected), (ascii(text), prep)
        assert built == {"status": "precondition", "continue": False, "messages": expected}, (ascii(text), built)
    assert not env.reports.exists(), "a refused run wrote a file"


def printed_by_main(mod, env, command, doc):
    """#158 finding 1: the command as the runner starts it, with a settings path that holds a lone surrogate and with the check that
    keeps the character out of the message switched off, so that the message holds it. The stdout refuses what UTF-8 cannot encode,
    as a real one does. The step must print JSON and not raise."""
    text = str(env.settings_path) + chr(0xD800)
    config = copy.deepcopy(env.config)
    config["fix_test"]["settings_file"] = text
    path = env.dir / "input.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    saved = sys.stdout
    sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    try:
        with mock.patch.object(mod.mc, "load_config", return_value=config), mock.patch.object(mod, "LONE_SURROGATE", re.compile("(?!)")):
            code = mod.main(["build_approvals.py", command, str(path)])
        sys.stdout.flush()
        raw = sys.stdout.buffer.getvalue()
    finally:
        sys.stdout = saved
    out = json.loads(raw.decode("utf-8"))
    assert (code, out["status"], out["continue"], out["messages"]) == (
        1, "precondition", False, [f"the fix test settings file {text} is missing or cannot be read"]), out


def case_a_message_that_holds_a_lone_surrogate_is_printed_as_json_by_prepare(mod, env):
    printed_by_main(mod, env, "prepare", prepare_input())


def case_a_message_that_holds_a_lone_surrogate_is_printed_as_json_by_build(mod, env):
    printed_by_main(mod, env, "build", {**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW})


def case_a_settings_file_that_starts_with_a_home_folder_is_read_as_approval_decide_reads_it(mod, env):
    # The shipped config names `~/.step-runner/fix-test.json`: `~` is expanded before the path is checked, and the text is
    # stripped first, as approval_decide.settings_path reads it, because the wiring hands the same text to both (issue 127).
    saved = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE")}
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(env.dir)
    try:
        assert Path.home() == env.dir
        for text in ("~/fix-test.json", "~\\fix-test.json", str(env.settings_path), f" {env.settings_path} ", " ~/fix-test.json ",
                     "\t~\\fix-test.json\n"):
            config = copy.deepcopy(env.config)
            config["fix_test"]["settings_file"] = text
            prep = mod.prepare(prepare_input(), config)
            assert (prep["status"], prep["continue"], prep["messages"]) == ("ok", True, []), (text, prep)
            built = mod.build({**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, config)
            assert built["status"] == "ok" and built["continue"] is True and len(built["requests"]) == 1, (text, built)
            shutil.rmtree(env.reports)
        # A message names the file as the config writes it, with no space at the ends, as approval_decide names it.
        config = copy.deepcopy(env.config)
        config["fix_test"]["settings_file"] = " ~/missing.json "
        out = mod.prepare(prepare_input(), config)
        assert out["messages"] == ["the fix test settings file ~/missing.json is missing or cannot be read"], out["messages"]
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def case_a_fix_test_settings_file_that_is_not_text_is_a_precondition_in_prepare_and_in_build(mod, env):
    # A typo in config.json gives the reason of a missing key, as approval_decide gives it, and never an AttributeError (#132 item 9).
    expected = ["config.json has no fix_test.settings_file"]
    for name, fix in (("missing key", {"runs": 3}), ("null", {"settings_file": None, "runs": 3}), ("a number", {"settings_file": 7, "runs": 3}),
                      ("a list", {"settings_file": [str(env.dir / "x.json")], "runs": 3}), ("an object", {"settings_file": {"a": 1}, "runs": 3}),
                      ("no fix_test", None)):
        config = copy.deepcopy(env.config)
        if fix is None:
            del config["fix_test"]
        else:
            config["fix_test"] = fix
        prep = mod.prepare(prepare_input(), config)
        built = mod.build({**prepare_input(), "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, config)
        assert (prep["status"], prep["continue"], prep["messages"]) == ("precondition", False, expected), (name, prep)
        assert built == {"status": "precondition", "continue": False, "messages": expected}, (name, built)


def case_a_report_dir_in_the_input_is_refused_and_never_read(mod, env):
    # write_report reads the report_dir of config.json only, so the approval file must be in that folder (issue 60).
    other = env.dir / "other"
    expected = [mod.REPORT_DIR_IN_INPUT]
    for value in (str(other), "reports", "", None):
        doc = {**prepare_input(), "report_dir": value}
        prep = mod.prepare(doc, env.config)
        built = mod.build({**doc, "variants_checks": {FID: passed_check("x")}, "resume_url": URL, "now": NOW}, env.config)
        assert (prep["status"], prep["continue"], prep["messages"]) == ("precondition", False, expected), (value, prep)
        assert built == {"status": "precondition", "continue": False, "messages": expected}, (value, built)
    # It comes right after the run key check: before variants_checks and resume_url are read (issue 127).
    out = mod.build({**prepare_input(), "report_dir": str(other)}, env.config)
    assert out == {"status": "precondition", "continue": False, "messages": expected}, out
    assert not other.exists() and not env.reports.exists(), "a refused run wrote a file"
    # The folder of the approval file is the one of the config, whatever a caller's document holds.
    assert mod.approval_path({"run_key": KEY, "report_dir": str(other)}, env.config, None) == env.reports / f"{KEY}.approval.json"
    # The run key is the first problem, as before.
    out = mod.prepare({**prepare_input(key="n8n-1-x"), "report_dir": str(other)}, env.config)
    assert out["messages"] == ["run_key must be the window key of the run, as 2026-12-05T06Z"], out
    # Like every other bad input, it moves the earlier approval file of the night aside, so the signer never finds it (issue 127).
    path, aside = env.reports / f"{KEY}.approval.json", env.reports / f"{KEY}.approval.replaced.json"
    first_build(mod, env)
    old = path.read_text(encoding="utf-8")
    out = run_build(mod, env, {FID: passed_check("x")}, report_dir="")
    assert out == {"status": "precondition", "continue": False,
                   "messages": [mod.REPORT_DIR_IN_INPUT, EARLIER.format(path=path, aside=aside)]}, out
    assert not path.exists() and aside.read_text(encoding="utf-8") == old
    # A report_dir that names another folder moves the earlier file of the config's folder aside, and none in the folder it names
    # (#132, field-2's N10).
    first_build(mod, env)
    aside2 = env.reports / f"{KEY}.approval.replaced.2.json"
    out = run_build(mod, env, {FID: passed_check("x")}, report_dir=str(other))
    assert out["messages"] == [mod.REPORT_DIR_IN_INPUT, EARLIER.format(path=path, aside=aside2)], out
    assert not path.exists() and aside2.exists() and not other.exists()


def case_a_step_output_with_no_known_status_word_is_an_error(mod, env):
    # As write_report.history_of reads it: an answer with no word of the contract is not a quiet night (issue 101, item 4).
    # A refusal of the runner has `error` and no status.
    ok = {"status": "ok", "continue": True}
    unknown = [{"error": "the runner refused"}, {"continue": True}, {"status": "fine", "continue": True}, {"status": None},
               {"status": ["error"]}, {"status": 7}, {},
               # A word in another letter case or with spaces at the ends is no word of the contract (issue 127).
               {"status": "OK", "continue": True}, {"status": "ok ", "continue": True}, {"status": "Error", "continue": False},
               {"status": "EMPTY", "continue": False}]
    for part in ("investigation", "number_check"):
        for value in unknown:
            entry = {"finding_id": FID, "investigation": inv_entry()["investigation"], "number_check": ok, part: value}
            for invs in ([entry], [entry, entry]):
                out = mod.prepare(prepare_input(invs=invs), env.config)
                assert out["status"] == "error" and out["continue"] is False, (part, value, len(invs), out)
    # The runner's answer around a good output is the output (step_output), so it is no failure either.
    wrapped = {"finding_id": FID, "investigation": {"exit_code": 0, "output": inv_entry()["investigation"]},
               "number_check": {"exit_code": 0, "output": ok}}
    out = mod.prepare(prepare_input(invs=[wrapped]), env.config)
    assert out["status"] == "ok" and out["continue"] is True, out
    out = mod.prepare(prepare_input(invs=[wrapped, wrapped]), env.config)
    assert out["status"] == "empty" and out["continue"] is False, out
    # The words that are not a failure are still no word: a night with them is quiet.
    for part in ("investigation", "number_check"):
        for word in ("ok", "empty"):
            entry = {"finding_id": FID, "investigation": inv_entry()["investigation"], "number_check": ok}
            entry[part] = {**entry[part], "status": word}
            for invs in ([entry], [entry, entry]):
                out = mod.prepare(prepare_input(findings=[finding(kind="blocking")], invs=invs), env.config)
                assert out["status"] == "empty", (part, word, len(invs), out)



def moving_clock(mod, moment):
    """Issue 336. A clock for one call, built on the module's own datetime: the first read gives `moment` and each later read
    is an hour after the one before, as when the host clock steps between two reads."""
    reads = []

    class MovingClock(mod.datetime):
        @classmethod
        def now(cls, tz=None):
            reads.append(None)
            return (moment + timedelta(hours=len(reads) - 1)).astimezone(tz)

    return MovingClock


def case_a_build_given_no_now_reads_the_clock_once_at_the_call(mod, env):
    # Issue 336. A clock read once at import would date every request at the import, and a read for each request would give
    # the second request another created_at and expires_at than the first. The two builds use their own folders, because a
    # second build in one folder reuses the requests of the first.
    # Issue 364 and 382: the moment is before the host clock and after it, so a build that takes the earlier of the import read and
    # the call read is caught on the side after it, and one that takes the later is caught on the side before it. Each build gets
    # a folder of its own, so the build with a now on each side does not find the requests of the build before it.
    checks = {"cpu_regression-a": passed_check("first"), "cpu_regression-b": passed_check("first")}
    doc = {**prepare_input(two_findings()), "variants_checks": checks, "resume_url": URL}
    for side, moment in (("before the host clock", NOW), ("after the host clock", AFTER_HOST_NOW)):
        given, other = Env(), Env()
        try:
            with_now = mod.build({**doc, "now": moment}, given.config)
            with mock.patch.object(mod, "datetime", moving_clock(mod, mc_common.parse_time(moment))):
                got = mod.build(doc, other.config)
        finally:
            given.close()
            other.close()
        assert got["status"] == "ok" and len(got["requests"]) == 2, (side, got)
        assert [r["request"] for r in got["requests"]] == [r["request"] for r in with_now["requests"]], (side, got)
        assert [r["request"]["created_at"] for r in got["requests"]] == [moment, moment], (side, got)


CASES = {name[5:]: fn for name, fn in sorted(globals().items()) if name.startswith("case_")}

CHECK_GO = 'or check.get("continue") is not True or not isinstance(passed, list)'
SETTING_PADDING = "or not doc[k].strip() or doc[k] != doc[k].strip()"
COPY_IS_SOURCE = 'if doc["database"].casefold() == doc["copy_of"].casefold():'
SLICE_FLAG = 'if finding.get("slice_truncated") is not False:'
SOURCE_OF_BUILD = '"variant_sql": variant_text(item, source, item["original_sql"])}]'
SETTINGS_CASE = "a_settings_file_that_reads_two_ways_or_names_the_source_as_the_copy_is_refused"
NOT_A_GO = "a_check_that_is_not_a_go_by_the_word_true_gets_no_request"
FINDINGS_ONLY = "the_source_and_the_original_text_come_only_from_the_findings"
FILE_ASIDE = "a_run_that_builds_nothing_moves_the_earlier_file_aside"
FAILED_CHECK = "a_failed_check_or_a_missing_check_gets_no_request_with_its_reasons"
EXACT_ACTION = "a_finding_with_two_passed_variants_builds_exactly_the_expected_action"
PARAMETERS = "a_parameterized_query_needs_a_compiled_value_for_each_parameter"
WRAP = "a_parameterized_query_is_tested_through_sp_executesql_with_its_compiled_values"
QUOTES = "a_body_and_a_string_value_that_hold_quotes_get_each_quote_doubled"
RERUN = "a_parameterized_query_keeps_its_request_id_on_a_rerun"
STORED_PLAIN = "a_stored_request_from_before_the_wrapper_is_not_reused"
SPLIT = "a_parameter_list_that_cannot_be_split_exactly_gets_no_request"
FORMS = "a_compiled_value_that_is_not_in_one_of_the_forms_gets_no_request"
ACCEPTED = "a_compiled_value_in_each_accepted_form_is_written_to_the_batch"
CUT_CASE = "a_compiled_value_that_the_plan_may_have_cut_gets_no_request"
DATETIME_CASE = "a_datetime_value_that_is_not_in_the_form_the_plan_writes_gets_no_request"
UNLISTED_CASE = "a_variable_that_is_not_in_the_list_gets_no_request"
UNITS_CASE = "a_compiled_value_of_256_utf16_units_gets_no_request"
SURROGATE_CASE = "a_lone_surrogate_in_a_compiled_value_does_not_stop_the_step"
TYPE_CASE = "a_declared_type_that_is_not_a_system_type_gets_no_request"
SYS_CASE = "a_datetime_with_the_sys_schema_takes_the_t_and_with_another_schema_gets_no_request"
CAPS_CASE = "a_datetime_parameter_with_capitals_in_its_name_takes_the_t"
OUTPUT_CASE = "a_datetime_output_parameter_takes_the_t"
END_CASE = "a_body_that_ends_with_a_string_or_a_name_gets_its_request"
SIGN_CASE = "a_name_with_a_sign_or_a_letter_past_ascii_is_its_own_variable"
STILL = "names_that_are_not_variables_do_not_stop_the_request"
NO_READ_CASE = "a_body_that_cannot_be_read_to_its_end_gets_no_request"
CASE_CLASH = "a_list_with_two_names_that_differ_only_in_letter_case_gets_no_request"
COMMENT_LIST = "a_comment_in_the_parameter_list_gets_no_request"
NUMBER_CHECK = "a_number_check_that_did_not_pass_gets_no_request"
PAGE = "a_page_with_no_row_or_several_rows_gets_no_request"
COST_BESIDE_OTHERS = "a_cost_row_beside_other_rows_is_the_one_that_gets_the_request"
NO_WRITE_UP = "an_investigation_with_no_write_up_gets_no_request"
SETTINGS_FILE = "no_settings_file_is_a_precondition_that_names_the_path"
MALFORMED = "a_malformed_check_is_a_precondition_that_names_the_variant"
WINDOW_KEY_CASE = "the_run_key_must_be_a_window_key"
BOM_CASE = "a_settings_file_and_a_stored_file_with_a_byte_order_mark_are_read"
EDITED_STORED = "a_stored_request_with_an_edited_variant_is_not_reused"
RECORD_CASE = "a_rerun_after_a_run_with_no_request_for_the_finding_keeps_its_request_id"
RUNS_IF = '        if (isinstance(stored_runs, int) and not isinstance(stored_runs, bool)\n                and {**again_action, "payload": {**again_action["payload"], "runs": stored_runs}} == entry["action"]):'
BROKEN_RECORD = "a_record_that_is_not_a_list_of_requests_is_a_precondition_and_is_left_as_it_is"
OWN_ACTION = "a_stored_request_that_is_not_the_request_of_its_action_is_not_reused"
WRITE_ORDER = ('        write_atomic(requests_path(path), json.dumps({"run_key": doc["run_key"], "requests": kept}, indent=2, ensure_ascii=False) + "\\n")\n'
               '        write_atomic(path, json.dumps(approval_file, indent=2, ensure_ascii=False) + "\\n")\n')
WRITE_SWAPPED = ('        write_atomic(path, json.dumps(approval_file, indent=2, ensure_ascii=False) + "\\n")\n'
                 '        write_atomic(requests_path(path), json.dumps({"run_key": doc["run_key"], "requests": kept}, indent=2, ensure_ascii=False) + "\\n")\n')

DUMP = '        json.dumps({"run_key": run_key, "requests": entries}, indent=2, ensure_ascii=False).encode("utf-8")\n'
NOTRUN = '    if word_of(check):\n'
DEEP_WRITE = "an_entry_that_the_write_cannot_give_back_for_depth_is_a_precondition"
CRASHED_CHECK = "one_investigation_with_a_number_check_that_crashed_is_not_a_quiet_night"
DEPTH_LIMIT = "a_record_nested_more_than_100_levels_is_a_precondition_in_prepare_and_in_build"
NO_ID = "a_finding_with_no_text_id_is_an_error_in_prepare_and_in_build"
NO_FINDING = "an_investigation_that_names_no_finding_is_an_error_in_prepare_and_in_build"
RELATIVE = "a_relative_settings_file_is_a_precondition_in_prepare_and_in_build"
REPORT_DIR = "a_report_dir_in_the_input_is_refused_and_never_read"
SETTINGS_NOT_TEXT = "a_fix_test_settings_file_that_is_not_text_is_a_precondition_in_prepare_and_in_build"
NO_WORD = "a_step_output_with_no_known_status_word_is_an_error"
HOME_CASE = "a_settings_file_that_starts_with_a_home_folder_is_read_as_approval_decide_reads_it"
SCALAR_PLUS_ONE = "        else:\n            deepest = max(deepest, depth)\n            continue\n"
CHILDREN = "        pending.extend((child, depth) for child in children)\n"
SAME_WORD = "a_finding_that_is_not_a_cpu_regression_or_has_no_server_gives_the_same_word_for_one_investigation_and_for_two"

# (name of the defect, text in build_approvals.py, its replacement, the case that must catch it)
PLANTS = [
    ("any kind gets an input", 'if finding.get("kind") != "cpu_regression":', "if False:",
     "prepare_gives_an_input_only_for_a_cpu_regression"),
    ("one word of the fix is enough", "not all(isinstance(fix.get(w)", "not any(isinstance(fix.get(w)",
     "a_fix_with_a_word_missing_gets_no_request"),
    ("a blank word counts as a word", " and fix[w].strip() for w in FIX_WORDS)", " for w in FIX_WORDS)",
     "a_fix_with_a_word_missing_gets_no_request"),
    ("an investigation with no write-up is used", 'if isinstance(inv, dict) and inv.get("continue") is True else None',
     "if isinstance(inv, dict) else None", NO_WRITE_UP),
    ("an investigation with continue 1 is used", 'and inv.get("continue") is True else None', 'and inv.get("continue") else None',
     NO_WRITE_UP),
    ("cut data is not checked", 'if inv.get("tool_data_truncated") is not False:', "if False:", "cut_data_gets_no_request"),
    ("an unknown cut counts as whole", 'if inv.get("tool_data_truncated") is not False:',
     'if inv.get("tool_data_truncated") is True:', "cut_data_gets_no_request"),
    ("a number check with continue false passes", ' or check.get("continue") is not True:\n        word', ":\n        word", NUMBER_CHECK),
    ("a number check with continue 1 passes", ' or check.get("continue") is not True:\n        word',
     ' or not check.get("continue"):\n        word', NUMBER_CHECK),
    ("a number check with another status passes", 'check, dict) or check.get("status") != "ok" or', "check, dict) or", NUMBER_CHECK),
    ("a missing number check passes", "if not isinstance(check, dict) or", "if isinstance(check, dict) and", NUMBER_CHECK),
    ("an unsupported number passes", 'if check.get("unsupported") not in (None, []):', "if False:",
     "a_number_check_with_an_unsupported_number_gets_no_request"),
    ("an unsupported value that is no list passes", 'if check.get("unsupported") not in (None, []):',
     'if isinstance(check.get("unsupported"), list) and check["unsupported"]:',
     "a_number_check_with_an_unsupported_number_gets_no_request"),
    ("an empty page gets a request", 'if not isinstance(rows, list) or not rows:', "if not isinstance(rows, list):", PAGE),
    ("the first of two cost rows is taken", "if len(candidates) > 1:", "if False:", PAGE),
    ("a page of one row only is a candidate (the old one-row rule)", "if len(candidates) > 1:", "if len(rows) != 1:", COST_BESIDE_OTHERS),
    ("every row is a candidate", '''    candidates = [r for r in rows if isinstance(r, dict) and isinstance(r.get("regression_reason"), str)
                  and "cost" in [part.strip() for part in r["regression_reason"].split(",")]]''',
     "    candidates = [r for r in rows if isinstance(r, dict)]", COST_BESIDE_OTHERS),
    ("a reason that holds the letters cost is a cost row", '''"cost" in [part.strip() for part in r["regression_reason"].split(",")]''',
     '''"cost" in r["regression_reason"]''', "a_page_with_no_cost_row_gets_no_request"),
    ("a cost part with padding is not a cost row", '''"cost" in [part.strip() for part in r["regression_reason"].split(",")]''',
     '''"cost" in r["regression_reason"].split(",")''', "a_cost_and_errors_row_is_a_candidate"),
    ("a reason is read as a whole, so cost,errors is not a cost row", '''"cost" in [part.strip() for part in r["regression_reason"].split(",")]''',
     '''r["regression_reason"].strip() == "cost"''', "a_cost_and_errors_row_is_a_candidate"),
    ("a row that is no object is counted", "isinstance(r, dict) and isinstance(r.get(\"regression_reason\"), str)\n                  and ",
     "isinstance(r, dict) and isinstance(r.get(\"regression_reason\"), str) or not isinstance(r, dict)\n                  and ", COST_BESIDE_OTHERS),
    ("a row with a reason that is no text is counted", "isinstance(r, dict) and isinstance(r.get(\"regression_reason\"), str)\n                  and ",
     "isinstance(r, dict) and (isinstance(r.get(\"regression_reason\"), (str, list))) and ", COST_BESIDE_OTHERS),
    ("the text flag is read on the first row", 'if row.get("query_text_truncated") is not False:',
     'if rows[0].get("query_text_truncated") is not False:', "every_rule_after_the_count_reads_the_cost_row"),
    ("the database check is read on the first row", 'if row.get("database_name") != settings["copy_of"]:',
     'if rows[0].get("database_name") != settings["copy_of"]:', "every_rule_after_the_count_reads_the_cost_row"),
    ("the source database is taken from the first row", 'source = {"server": server, "database": row["database_name"], "query_id": query_id}',
     'source = {"server": server, "database": rows[0]["database_name"], "query_id": query_id}', "every_rule_after_the_count_reads_the_cost_row"),
    ("two cost rows of one query_id count as one", "if len(candidates) > 1:", "if len({c.get(\"query_id\") for c in candidates}) > 1:",
     "two_cost_rows_with_one_query_id_in_two_databases_are_two"),
    ("a page with no reason on any row gets the no-cost reason", 'if not any(isinstance(r, dict) and "regression_reason" in r for r in rows):',
     "if False:", "a_page_whose_rows_say_no_reason_gets_its_own_reason"),
    ("a reason that is no text counts as no reason", '"regression_reason" in r for r in rows', 'isinstance(r.get("regression_reason"), str) for r in rows',
     "a_page_with_no_cost_row_gets_no_request"),
    ("a page with no cost row is not refused", "    if not candidates:\n", "    if False:\n",
     "a_page_with_no_cost_row_gets_no_request"),
    ("a cut page of one row passes", SLICE_FLAG, "if False:", "a_page_that_is_not_known_to_be_whole_gets_no_request"),
    ("a cut page with no cost row says it holds none", SLICE_FLAG, 'if finding.get("slice_truncated") is not False and candidates:',
     "a_page_that_is_not_known_to_be_whole_gets_no_request"),
    ("a page with no flag counts as whole", SLICE_FLAG, 'if finding.get("slice_truncated") is True:',
     "a_page_that_is_not_known_to_be_whole_gets_no_request"),
    ("a blank query text passes", "not isinstance(sql, str) or not sql.strip()", "not isinstance(sql, str)", "no_query_text_gets_no_request"),
    ("a text that is not text passes", "if not isinstance(sql, str) or not sql.strip():", "if sql is None or not str(sql).strip():",
     "no_query_text_gets_no_request"),
    ("a true query_id passes", "if isinstance(query_id, bool) or not isinstance(query_id, int):",
     "if not isinstance(query_id, int):", "no_query_id_gets_no_request"),
    ("a query_id that is not whole passes", "or not isinstance(query_id, int):", ":", "no_query_id_gets_no_request"),
    ("a preview of the text passes", 'if row.get("query_text_truncated") is not False:', 'if row.get("query_text_truncated") is True:',
     "a_query_text_preview_gets_no_request"),
    ("a preview is not checked", 'if row.get("query_text_truncated") is not False:', "if False:", "a_query_text_preview_gets_no_request"),
    ("the original is not read by the rules that always apply", "    held = check_variants.original_problems(sql, split[1], split[2]) if split else check_variants.original_problems(sql)\n", "    held = []\n",
     "an_original_that_meets_a_rule_that_is_always_applied_gets_no_request"),
    ("build does not read the original by the rules that always apply", "    held = check_variants.original_problems(sql, split[1], split[2]) if split else check_variants.original_problems(sql)\n",
     "    held = []\n", "build_makes_no_request_for_an_original_that_meets_a_rule_that_is_always_applied"),
    ("the original is read with no parameter list", "    held = check_variants.original_problems(sql, split[1], split[2]) if split else check_variants.original_problems(sql)\n",
     "    held = check_variants.original_problems(sql)\n",
     "an_original_that_gives_a_call_a_parameter_gets_no_request_and_a_quoted_name_does_not"),
    ("the original is read with its list in front for the call rule", "    held = check_variants.original_problems(sql, split[1], split[2]) if split else check_variants.original_problems(sql)\n",
     "    held = check_variants.original_problems(sql, split[1], sql) if split else check_variants.original_problems(sql)\n",
     "an_original_that_gives_a_call_a_parameter_gets_no_request_and_a_quoted_name_does_not"),
    ("any database gets a request", 'if row.get("database_name") != settings["copy_of"]:', "if False:",
     "another_database_gets_no_request"),
    ("the database is compared in any case", 'row.get("database_name") != settings["copy_of"]',
     'str(row.get("database_name")).casefold() != settings["copy_of"].casefold()', "another_database_gets_no_request"),
    ("a finding with no server gets a request", 'if not isinstance(server, str) or not server.strip():', "if False:",
     "a_finding_with_no_server_gets_no_request"),
    ("a blank server passes", 'if not isinstance(server, str) or not server.strip():', "if not isinstance(server, str):",
     "a_finding_with_no_server_gets_no_request"),
    ("a repeated finding id gets an input", 'if uses[fid] > 1:', "if False:", "findings_with_one_id_get_no_request"),
    ("parameters are not looked for", 'if not re.match(r"\\(\\s*@", text):', "if True:", PARAMETERS),
    ("a missing compiled value passes", "if missing:\n            return", "if False:\n            return", PARAMETERS),
    ("a compiled value that is no text gets the reason of a form", "        if not_text:\n", "        if False:\n",
     "a_compiled_value_that_is_not_text_gets_no_request"),
    ("a row with no compiled values is told it may hold a local variable", "        if not isinstance(raw, dict):\n            return \"the data holds no compiled values for the query's parameters\", None, None\n",
     "        raw = raw if isinstance(raw, dict) else {}\n", PARAMETERS),
    ("a parameter with no value is not told it may be a local variable", ' + LOCAL_VARIABLE, None, None', ', None, None', PARAMETERS),
    ("a value that is no form passes", "        if bad:\n            return", "        if False:\n            return",
     "a_compiled_value_that_is_not_in_one_of_the_forms_gets_no_request"),
    ("a bracket opens a parameter list", r'if not re.match(r"\(\s*@", text):', r'if not re.match(r"\(", text):', PARAMETERS),
    ("the parameters are sorted by name", '[{"name": n, "value": given[n.casefold()]} for n in names]',
     '[{"name": n, "value": given[n.casefold()]} for n in sorted(names)]', "the_parameters_keep_the_order_of_the_query"),
    ("two compiled names that differ in letter case keep one", "if len(given) != len(raw):", "if False:",
     "compiled_values_with_names_that_differ_only_in_letter_case_get_no_request"),
    ("the original text is the agent's summary", '"original_sql": sql,', '"original_sql": result.get("summary"),',
     "the_original_text_is_the_text_of_lite_never_the_investigation"),
    ("a missing settings file passes", "    if reason:\n        return None, precondition(reason, variants_inputs=[]",
     "    if False:\n        return None, precondition(reason, variants_inputs=[]", SETTINGS_FILE),
    ("a blank setting passes", SETTING_PADDING, "or doc[k] != doc[k].strip()", SETTINGS_FILE),
    ("a padded setting passes", SETTING_PADDING, "or not doc[k].strip()", SETTINGS_CASE),
    ("a slash in the server or the database passes", 'or (k in ("server", "database") and "/" in doc[k])]', "]", SETTINGS_CASE),
    ("a copy that is the source passes", COPY_IS_SOURCE, "if False:", SETTINGS_CASE),
    ("the copy is the source in another letter case", COPY_IS_SOURCE, 'if doc["database"] == doc["copy_of"]:', SETTINGS_CASE),
    ("the settings path is not expanded", 'if text.startswith(("~/", "~\\\\")):', "if False:",
     "the_settings_file_is_the_one_the_config_names_with_a_home_folder"),
    ("a ledger key is a run key", "if not isinstance(key, str) or not WINDOW_KEY.fullmatch(key):", "if not isinstance(key, str):",
     WINDOW_KEY_CASE),
    ("a window key with a suffix passes", "WINDOW_KEY.fullmatch(key)", "WINDOW_KEY.match(key)", WINDOW_KEY_CASE),
    ("a window key with a final newline passes", "WINDOW_KEY.fullmatch(key)", 'WINDOW_KEY.fullmatch(key.rstrip("\\n"))', WINDOW_KEY_CASE),
    ("a window key in other digits passes", 'WINDOW_KEY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z")',
     r'WINDOW_KEY = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}Z")', WINDOW_KEY_CASE),
    ("NaN is read as a number", "[argv[0]] + argv[2:], strict=True)", "[argv[0]] + argv[2:], strict=False)",
     "nan_and_infinity_in_the_input_are_refused_by_the_reader"),
    ("the variants are numbered from 3", "enumerate(passed, 2)", "enumerate(passed, 3)", EXACT_ACTION),
    ("the run key of the request is changed", 'made = approval_gate.request({"action": action, "run_key": doc["run_key"],',
     'made = approval_gate.request({"action": action, "run_key": doc["run_key"] + "x",', EXACT_ACTION),
    ("another approver", '"approvers": [settings["approver_key_owner"]]', '"approvers": ["someone.else"]', EXACT_ACTION),
    ("the target is the source database", """"target": f"{settings['server']}/{settings['database']}", "payload": payload}""",
     """"target": f"{settings['server']}/{source['database']}", "payload": payload}""",
     EXACT_ACTION),
    ("another time limit", 'approval["expires_in_minutes"]', "240", EXACT_ACTION),
    ("the source is taken from the prepare given", 'settings, words, carried = derived["settings"], derived["words"], derived["skipped"]',
     'settings, words, carried = derived["settings"], derived["words"], derived["skipped"]\n'
     '    derived["sources"] = (doc.get("prepare") or {}).get("sources") or derived["sources"]', FINDINGS_ONLY),
    ("the original text is taken from the prepare given", "make_action(fid, item, source, passed, settings, config), False)",
     'make_action(fid, {**item, "original_sql": ((doc.get("prepare") or {}).get("variants_inputs") or [item])[0]["original_sql"]}, '
     'source, passed, settings, config), False)', FINDINGS_ONLY),
    ("a source in another database gets a request", 'if source["database"] != settings["copy_of"]:', "if False:",
     "a_source_that_is_not_in_the_database_of_the_copy_gets_no_request"),
    ("the original text is stripped", SOURCE_OF_BUILD, '"variant_sql": variant_text(item, source, item["original_sql"].strip())}]',
     "the_original_text_keeps_its_spaces_at_the_ends"),

    ("a variant that is no object passes", "not isinstance(v, dict) or ", "", MALFORMED),
    ("a variant with no name passes", 'or not is_text(v.get("variant_name"))', "", MALFORMED),
    ("a variant with no text passes", 'or not is_text(v.get("variant_sql"))', "", MALFORMED),
    ("the compiled values are not in the action", 'if "parameters" in source:', "if False:",
     "a_parameterized_query_carries_its_compiled_values_in_the_action"),
    ("a check with continue false passes", CHECK_GO, "or not isinstance(passed, list)", FAILED_CHECK),
    ("a check with continue 1 passes", CHECK_GO, 'or not check.get("continue") or not isinstance(passed, list)', NOT_A_GO),
    ("an empty list of passed variants builds a request", "or not isinstance(passed, list) or not passed:", "or not isinstance(passed, list):",
     NOT_A_GO),
    ("variants that are no list pass", " or not isinstance(passed, list) or not passed:", " or not passed:", NOT_A_GO),
    ("a check with another status passes", 'if check.get("status") != "ok" or check.get("continue") is not True',
     'if check.get("continue") is not True', FAILED_CHECK),
    ("a missing check is read as passed", "if check is None:", "if False:", FAILED_CHECK),
    ("the reasons of the check are dropped", '"reasons": check_reasons(check)}', '"reasons": []}', FAILED_CHECK),
    ("the signer is not asked", "    if problems:\n        # The approver's signer", "    if False:\n        # The approver's signer",
     "a_file_that_the_signer_would_refuse_is_not_written"),
    ("the file holds another time limit", '"expires_at": requests[0]["request"]["expires_at"],', '"expires_at": "2099-01-01T00:00:00Z",',
     "the_approval_file_is_one_the_signer_accepts"),
    ("the wait ends at the limit of the requests", "+ timedelta(seconds=60))", "+ timedelta(seconds=0))",
     "the_approval_file_is_one_the_signer_accepts"),
    ("the wait ends at the start plus the minutes, with no 60 s",
     'mc.iso_z(max(mc.parse_time(r["request"]["expires_at"]) for r in requests) + timedelta(seconds=60))',
     'mc.iso_z(now + timedelta(minutes=approval["expires_in_minutes"]))', "the_approval_file_is_one_the_signer_accepts"),
    ("the wait is given with no request", '    if not requests:\n        return out\n',
     '    if not requests:\n        return {**out, "wait_until": mc.iso_z(now)}\n',
     "a_failed_check_or_a_missing_check_gets_no_request_with_its_reasons"),
    ("the file has another name", 'f"{doc[\'run_key\']}.approval.json"', 'f"{doc[\'run_key\']}.json"',
     "the_approval_file_is_one_the_signer_accepts"),
    ("a rerun keeps the old file", "os.replace(tmp, path)", "(os.replace(tmp, path) if not path.exists() else os.unlink(tmp))",
     "a_rerun_gives_the_same_request_ids_and_replaces_the_file"),
    ("a second move aside overwrites the first", "    while aside.exists():", "    while False:",
     "a_second_move_aside_never_overwrites_the_first"),
    ("a run that built a file moves it aside", 'if "approval_file" in out or not path.exists():', "if not path.exists():",
     "a_rerun_gives_the_same_request_ids_and_replaces_the_file"),
    ("the earlier file is left in place", "os.replace(path, aside)", "pass", FILE_ASIDE),
    ("the move aside is not said", 'else:\n        out["messages"] = out["messages"] + [f"the earlier approval file {path} was moved aside to',
     'else:\n        pass\n        _ = [f"the earlier approval file {path} was moved aside to', FILE_ASIDE),
    ("a failed move aside is not caught", 'except OSError as e:\n        out["messages"]', 'except KeyError as e:\n        out["messages"]',
     "a_file_that_cannot_be_moved_aside_is_named"),
    ("a file with no request is written", "    if not requests:\n        return out", "    if False:\n        return out",
     "a_prepare_with_no_inputs_builds_nothing"),
    ("a missing resume_url passes", "not isinstance(resume_url, str) or not resume_url.strip()", "not isinstance(resume_url, str)",
     "build_needs_the_settings_file_and_its_inputs"),
    ("variants_checks is not required", "if not isinstance(checks, dict):", "if False:", "build_needs_the_settings_file_and_its_inputs"),
    ("the values come from the given object", '[{"name": n, "value": given[n.casefold()]} for n in names]',
     '[{"name": k, "value": v} for k, v in raw.items()]', "compiled_values_that_the_query_does_not_name_are_not_in_the_action"),
    ("an investigation that was partly checked gets a request", 'if inv.get("status") != "ok":', "if False:",
     "an_investigation_that_was_only_partly_checked_gets_no_request"),
    ("the status is ok when each prepare check failed", 'mc.worst(d["words"]) or ("ok" if has_request else "empty")', '"ok" if has_request else "empty"',
     "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("the status is empty when each variants check failed", 'mc.worst(words) or ("ok" if requests else "empty")',
     '"ok" if requests else "empty"', "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("a variants check that could not run is not counted", "        if checked:\n", "        if False:\n",
     "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("a variants check is counted by the old rule, its status word only", "        checked = word_of(check)\n",
     '        checked = check.get("status") if check.get("status") in mc.WORST_FIRST else None\n',
     "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("a number check that could not run is not counted", '    if word_of(check):\n',
     '    if False:\n', "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("the key of another night passes", 'if derived_key != doc["run_key"]:', "if False:",
     "a_run_key_that_is_not_the_key_of_the_window_is_refused"),
    ("a window with no valid end passes", "    except (KeyError, TypeError, ValueError):\n        return None, precondition(\"the findings hold no valid window",
     "    except (TypeError, ValueError):\n        return None, precondition(\"the findings hold no valid window",
     "a_run_key_that_is_not_the_key_of_the_window_is_refused"),
    ("the variants are not checked again", 'if again["status"] != "ok" or again["continue"] is not True or len(again["variants"]) != len(passed):',
     "if False:", "each_passed_variant_must_pass_the_variants_check_again"),
    # The name rules of the check refuse a name first, so a variant named original or not in ASCII gets the reason of the check.
    ("the variants are not checked again, so a name is refused by this step alone",
     'if again["status"] != "ok" or again["continue"] is not True or len(again["variants"]) != len(passed):',
     "if False:", "a_variant_named_original_gets_no_request"),
    ("the variants are not checked again, so a name that is not ASCII is refused by this step alone",
     'if again["status"] != "ok" or again["continue"] is not True or len(again["variants"]) != len(passed):',
     "if False:", "a_name_that_is_not_ascii_gets_no_request"),
    ("one variant of several is enough after the check", ' or len(again["variants"]) != len(passed):', ":",
     "each_passed_variant_must_pass_the_variants_check_again"),
    ("shows is cut to 300 characters", '"request": req, "shows": made["shows"], "reused": again})',
     '"request": req, "shows": made["shows"][:300], "reused": again})', "the_text_of_the_original_and_the_variants_reaches_the_approver_exactly"),
    ("the white space of a variant is made single spaces", '"variant_sql": variant_text(item, source, v["variant_sql"])}',
     '"variant_sql": variant_text(item, source, " ".join(v["variant_sql"].split()))}', "the_text_of_the_original_and_the_variants_reaches_the_approver_exactly"),
    ("the white space of the original is made single spaces", SOURCE_OF_BUILD,
     '"variant_sql": variant_text(item, source, " ".join(item["original_sql"].split()))}]', "the_text_of_the_original_and_the_variants_reaches_the_approver_exactly"),
    ("a refusal by the gate is not caught", 'if made.get("status") != "ok":', "if False:",
     "a_request_that_the_gate_refuses_leaves_the_other_finding_its_request"),
    ("a stored request is not reused", "        elif fid in stored:\n            # A rerun", "        elif False:\n            # A rerun",
     "a_rerun_with_other_variants_makes_the_same_request"),
    ("a stored request that does not match is reused", 'elif fid in stored and not stored_matches(stored[fid], fid, source, variant_text(variants_input, source, variants_input["original_sql"]), settings):',
     "elif False:", "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored kind is not compared", 'action["kind"] == ACTION_KIND and ', "", "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored target is not compared", "action[\"target\"] == f\"{settings['server']}/{settings['database']}\"", "True",
     "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored source is not compared",
     'payload["source"] == {"server": source["server"], "database": source["database"], "query_id": source["query_id"]}', "True",
     "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored copy is not compared", 'payload["copy"] == {"server": settings["server"], "database": settings["database"]}', "True",
     "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored original text is not compared", 'payload["variants"][0] == {"variant_id": 1, "variant_name": "original", "variant_sql": sql}',
     "True", "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("the stored parameters are not compared", 'and payload.get("parameters") == source.get("parameters")', "and True",
     "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("a reused request is not made again", 'ready.append((fid, r["entry"]["action"], True))', "pass",
     "a_rerun_makes_new_requests_beside_the_reused_one"),
    ("a record that cannot be read is an empty record", "    except FileNotFoundError:\n        return {}, [], None\n",
     "    except (OSError, ValueError, KeyError, TypeError):\n        return {}, [], None\n", BROKEN_RECORD),
    ("a record that is a folder is not there", "    except FileNotFoundError:\n", "    except OSError:\n", BROKEN_RECORD),
    ("a record whose requests are no list is an empty record",
     '        if not isinstance(entries, list):\n            raise TypeError("requests is not a list")\n',
     "        entries = entries if isinstance(entries, list) else []\n", BROKEN_RECORD),
    ("a settings file with a byte order mark is read", 'doc = json.loads(expand(text).read_text(encoding="utf-8-sig"))',
     'doc = json.loads(expand(text).read_text(encoding="utf-8"))', BOM_CASE),
    ("a stored file with a byte order mark is read", 'doc = json.loads(path.read_text(encoding="utf-8-sig"))',
     'doc = json.loads(path.read_text(encoding="utf-8"))', BOM_CASE),
    ("a stored variant is not checked again",
     'refused = stored_problem(variants_input, stored[fid], source, settings, config, doc["run_key"])', "refused = None",
     EDITED_STORED),
    ("a stored variant that is no text passes", '    if not all(is_text(v["variant_name"]) and is_text(v["variant_sql"]) for v in variants):',
     "    if False:", EDITED_STORED),
    ("a stored variant that is no object passes", '    except (KeyError, TypeError):\n        return {"finding_id"',
     '    except KeyError:\n        return {"finding_id"', EDITED_STORED),
    ("one stored variant of several is enough", ' or len(again["variants"]) != len(variants):', ":", EDITED_STORED),
    ("a stored action that differs from the made one is reused", "    if again_action != entry[\"action\"]:", "    if False:", EDITED_STORED),
    ("a bad input leaves the earlier file", 'if "approval_file" in out or not path.exists():',
     'if "approval_file" in out or not path.exists() or "requests" not in out:', "a_run_with_a_bad_input_moves_the_earlier_file_aside"),
    ("build does not check the run key itself", "    problem = window_key_problem(doc)\n    if problem:\n        return precondition(problem)\n    path = approval_path",
     "    path = approval_path", "a_bad_run_key_moves_no_file"),
    ("build refuses a report_dir before it finds the approval path",
     "    problem = window_key_problem(doc)\n    if problem:\n        return precondition(problem)\n    path = approval_path",
     "    problem = input_problem(doc)\n    if problem:\n        return precondition(problem)\n    path = approval_path", REPORT_DIR),
    ("make_requests reads the report_dir after the other inputs",
     '    problem = input_problem(doc)\n    if problem:\n        return precondition(problem)\n    checks = doc.get("variants_checks")\n',
     '    checks = doc.get("variants_checks")\n', REPORT_DIR),
    ("a write error leaves the earlier file", 'if "approval_file" in out or not path.exists():',
     'if "approval_file" in out or not path.exists() or out["status"] == "error":', "a_file_that_cannot_be_written_moves_the_earlier_file_aside"),
    ("a stored entry with no request_id is used", 'isinstance(fid, str) and isinstance(entry.get("request_id"), str) and fid not in stored',
     "isinstance(fid, str) and fid not in stored", "a_stored_entry_with_no_request_id_is_not_a_stored_request"),
    ("the record is read from the approval file", "record_path = requests_path(path if path is not None else approval_path(doc, config, None))",
     "record_path = path if path is not None else approval_path(doc, config, None)", RECORD_CASE),
    ("the record forgets the requests of an earlier run", 'kept = list(derived["entries"]) + [', "kept = [", RECORD_CASE),
    ("a rerun adds a request for a finding that the record already holds", '        record = derived["record"]\n', "        record = {}\n",
     "a_rerun_with_the_same_input_leaves_the_record_as_it_is"),
    ("the last of two investigations is used", "        elif inv_uses.get(fid, 0) > 1:", "        elif False:",
     "two_investigations_for_one_finding_give_no_request"),
    ("an investigation that could not run is not counted", 'if word_of(inv):\n        # As',
     "if False:\n        # As", "an_investigation_that_could_not_run_is_not_a_quiet_night"),
    ("the words of two investigations for one finding are not counted",
     "            # Their words count as one investigation's would: two that could not run are not a quiet night (#67).\n"
     "            words.extend(investigation_words(invs, fid))\n",
     "            # Their words count as one investigation's would: two that could not run are not a quiet night (#67).\n            pass\n",
     "an_investigation_that_could_not_run_is_not_a_quiet_night"),
    ("the words of the first of two investigations only are counted",
     '    for e in invs:\n        if not (isinstance(e, dict) and e.get("finding_id") == fid):',
     '    for e in invs[:1]:\n        if not (isinstance(e, dict) and e.get("finding_id") == fid):',
     "an_investigation_that_could_not_run_is_not_a_quiet_night"),
    ("the stored payload_hash is not compared with the action", 'if (entry.get("payload_hash") != approval_gate.payload_hash(entry["action"])',
     "if (False", OWN_ACTION),
    ("the stored request_id is not compared with the one of the action and the run key",
     'or not request_id_is_derived({"request_id": entry["request_id"], "run_key": run_key, "payload_hash": entry["payload_hash"]})):',
     "or False):", OWN_ACTION),
    ("the stored request_id is compared with the one of another night", '"run_key": run_key, "payload_hash": entry["payload_hash"]})):',
     '"run_key": "2026-01-14T06Z", "payload_hash": entry["payload_hash"]})):', OWN_ACTION),
    ("a refused stored request does not say how to get a fresh one", 'skipped.append({**refused, "reason": refused["reason"] + fresh_hint(doc["run_key"])})',
     'skipped.append(refused)', EDITED_STORED),
    ("a stored request of another source does not say how to get a fresh one", '"source, copy or original text" + fresh_hint(doc["run_key"])})',
     '"source, copy or original text"})', "a_stored_request_that_does_not_match_this_run_is_not_reused"),
    ("a changed runs setting reads as an edit", RUNS_IF, "        if False:", "a_changed_runs_setting_gets_its_own_reason"),
    ("a changed runs of the file reads as an edit", RUNS_IF, "        if False:", EDITED_STORED),
    ("a stored runs that is no whole number is printed", "        if (isinstance(stored_runs, int) and not isinstance(stored_runs, bool)\n",
     "        if (True\n", "a_changed_runs_setting_gets_its_own_reason"),
    ("a request with another ID than the stored one is used", 'if again and req["request_id"] != derived["reused"][fid]["entry"]["request_id"]:',
     "if False:", "a_made_id_that_is_not_the_stored_id_gives_no_request"),
    ("the approval file is written before the record, so its failure loses the ID", WRITE_ORDER, WRITE_SWAPPED,
     "a_request_keeps_its_id_when_only_the_approval_file_cannot_be_written"),
    ("the record is written after the approval file", WRITE_ORDER, WRITE_SWAPPED, "the_record_is_written_before_the_approval_file"),
    ("each rerun adds a copy of each reused request to the record",
     'kept = list(derived["entries"]) + [r for r in approval_requests if r["action"]["payload"]["finding_id"] not in record]',
     'kept = list(derived["entries"]) + approval_requests', "a_rerun_with_the_same_input_leaves_the_record_as_it_is"),
    ("the record is written without the requests of the earlier runs", 'kept = list(derived["entries"]) + [', "kept = [",
     "two_runs_in_a_row_with_no_request_for_a_finding_keep_its_request_id"),
    ("a write keeps only the entries that are requests of this step",
     'kept = list(derived["entries"]) + [', "kept = list(record.values()) + [",
     "an_entry_that_is_not_a_request_of_this_step_stays_in_the_record"),
    ("a record that is nested too deep is a crash", "except (OSError, ValueError, KeyError, TypeError, RecursionError):",
     "except (OSError, ValueError, KeyError, TypeError):", "a_record_that_json_cannot_read_for_depth_is_a_precondition"),
    ("a record with no read right is an empty record", "    except FileNotFoundError:\n        return {}, [], None\n",
     "    except (FileNotFoundError, PermissionError):\n        return {}, [], None\n", "a_record_that_cannot_be_read_is_a_precondition"),
    ("the words of two investigations skip step_output", "            word = word_of(step_output(e.get(part)))\n",
     "            word = word_of(e.get(part))\n", "two_investigations_that_crashed_are_not_a_quiet_night"),
    ("the words of the number checks of two investigations are not counted", 'for part in ("investigation", "number_check"):',
     'for part in ("investigation",):',
     "two_investigations_with_number_checks_that_could_not_run_are_not_a_quiet_night"),
    ("the last of two entries for one finding is used", 'isinstance(entry.get("request_id"), str) and fid not in stored:',
     'isinstance(entry.get("request_id"), str):', "the_first_entry_of_a_finding_in_the_record_is_its_request"),
    ("a stored payload with no runs stops the step", 'stored_runs = entry["action"]["payload"].get("runs")',
     'stored_runs = entry["action"]["payload"]["runs"]', "a_stored_request_with_no_runs_is_not_reused"),
    ("the stored hash is not the hash of the action that this run makes",
     '            or entry["payload_hash"] != approval_gate.payload_hash(again_action)\n', "",
     "a_stored_action_with_a_recomputed_hash_is_still_the_action_this_run_makes"),
    ("the words of findings with one id are not counted",
     "            # The words of its investigation count as for one finding: a night where it could not run is not a quiet night (#67).\n"
     "            words.extend(investigation_words(invs, fid))\n", "",
     "findings_with_one_id_keep_the_word_of_their_investigation"),
    ("a relative report_dir is under the working folder", "        folder = mc.HERE / folder", "        folder = Path.cwd() / folder",
     "a_relative_report_dir_is_under_the_engine_folder"),
    ("build adds to the requests of the approval file, not of the record", '        record = derived["record"]\n',
     '        record = read_stored(path, doc["run_key"])[0] or {}\n', "two_runs_in_a_row_with_no_request_leave_one_entry_for_each_finding"),
    ("a write drops a second entry of a finding and an entry with no text ID", 'kept = list(derived["entries"]) + [',
     'kept = [e for e in derived["entries"] if not isinstance(e, dict) or "action" not in e or e in list(record.values())] + [',
     "each_kind_of_entry_that_is_not_a_request_stays_in_the_record"),
    ("only error counts for findings with one id", "is not a quiet night (#67).\n            words.extend(investigation_words(invs, fid))",
     'is not a quiet night (#67).\n            words.extend(w for w in investigation_words(invs, fid) if w == "error")',
     "findings_with_one_id_keep_each_word_of_their_investigations"),
    ("findings with one id skip the number check", "is not a quiet night (#67).\n            words.extend(investigation_words(invs, fid))",
     'is not a quiet night (#67).\n            words.extend(investigation_words([{k: v for k, v in e.items() if k != "number_check"} '
     "for e in invs if isinstance(e, dict)], fid))", "findings_with_one_id_keep_each_word_of_their_investigations"),
    ("findings with one id read the last investigation only", "is not a quiet night (#67).\n            words.extend(investigation_words(invs, fid))",
     "is not a quiet night (#67).\n            words.extend(investigation_words([by_id[fid]] if fid in by_id else [], fid))",
     "findings_with_one_id_keep_each_word_of_their_investigations"),
    ("the number checks of two investigations skip step_output", "            word = word_of(step_output(e.get(part)))\n",
     '            word = word_of(step_output(e.get(part)) if part == "investigation" else e.get(part))\n',
     NO_WORD),
    ("only error counts for the number checks of two investigations", '            if word:\n',
     '            if word and (word == "error" or part != "number_check"):\n',
     "two_investigations_with_crashed_or_unavailable_number_checks_are_not_a_quiet_night"),
    ("a number check that could not run for one investigation is not counted",
     '    if word_of(check):\n', '    if False:\n',
     "one_investigation_with_a_number_check_that_could_not_run_is_not_a_quiet_night"),
    ("an entry that the write cannot give back is read as a record",
     '        json.dumps({"run_key": run_key, "requests": entries}, indent=2, ensure_ascii=False).encode("utf-8")\n', "",
     "a_record_that_cannot_be_written_back_is_a_precondition"),
    ("the re-dump has no indent", DUMP,
     '        json.dumps({"run_key": run_key, "requests": entries}, ensure_ascii=False).encode("utf-8")\n',
     DEEP_WRITE),
    ("the re-dump lets RecursionError crash the step", DUMP,
     "        try:\n    " + DUMP + "        except RecursionError:\n            raise RuntimeError('crash')\n", DEEP_WRITE),
    ("the re-dump swallows RecursionError", DUMP,
     "        try:\n    " + DUMP + "        except RecursionError:\n            pass\n", DEEP_WRITE),
    ("the number check of one investigation skips step_output", 'check = step_output(entry.get("number_check")) if isinstance(entry, dict) else None',
     'check = entry.get("number_check") if isinstance(entry, dict) else None', NO_WORD),
    ("the number check of one investigation is read only when the investigation gave no word",
     'check = step_output(entry.get("number_check")) if isinstance(entry, dict) else None',
     'check = step_output(entry.get("number_check")) if isinstance(entry, dict) and not words else None', CRASHED_CHECK),
    ("the number check of one investigation is counted only when the investigation gave no word", NOTRUN,
     '    if word_of(check) and not word_of(inv):\n',
     CRASHED_CHECK),
    ("a record nested deeper than the limit is read", "    if nesting_depth(doc) > MAX_RECORD_DEPTH:\n", "    if False:\n", DEPTH_LIMIT),
    ("a record at the limit is refused", "if nesting_depth(doc) > MAX_RECORD_DEPTH:", "if nesting_depth(doc) >= MAX_RECORD_DEPTH:", DEPTH_LIMIT),
    ("the depth of a record is measured by objects only", "        elif isinstance(item, list):\n            children = item\n",
     "        elif False:\n            children = item\n", DEPTH_LIMIT),
    ("the depth of a record is measured by lists only", "        if isinstance(item, dict):\n            children = item.values()\n",
     "        if False:\n            children = item.values()\n", DEPTH_LIMIT),
    ("the words are counted after the kind rule", "    entry = investigations.get(fid)\n",
     '    if finding.get("kind") != "cpu_regression":\n        return "the finding is not a CPU regression, so its fix stays as words", None, None\n'
     "    entry = investigations.get(fid)\n", SAME_WORD),
    ("the words are counted after the server rule", "    entry = investigations.get(fid)\n",
     '    if not isinstance(finding.get("server"), str) or not finding["server"].strip():\n        return "the finding names no server", None, None\n'
     "    entry = investigations.get(fid)\n", SAME_WORD),
    ("a finding with no text id is not refused",
     'f"finding {n} has no text id" for n, f in enumerate(findings, 1) if not (isinstance(f, dict) and isinstance(f.get("id"), str))]',
     'f"finding {n} has no text id" for n, f in enumerate(findings, 1) if False]', NO_ID),
    ("malformed input is a precondition", '{"status": "error", "continue": False, "messages": malformed,',
     '{"status": "precondition", "continue": False, "messages": malformed,', NO_ID),
    ("build answers a malformed input with its first message only", 'return {"status": err["status"], "continue": False, "messages": err["messages"]}',
     'return {"status": err["status"], "continue": False, "messages": err["messages"][:1]}', NO_ID),
    ("malformed input is not refused", "    if malformed:\n", "    if False:\n", NO_FINDING),
    ("an investigation that is no object is not refused", 'messages.append(f"investigation {n} is not an object")',
     "pass", NO_FINDING),
    ("an investigation with no text finding_id is not refused", 'messages.append(f"investigation {n} has no text finding_id")', "pass", NO_FINDING),
    ("an investigation for a finding that is not there is not refused", '        elif e["finding_id"] not in ids:\n', "        elif False:\n", NO_FINDING),
    ("the finding_id of an investigation is not cut in the message", "{json.dumps(e['finding_id'][:60])}", "{json.dumps(e['finding_id'])}", NO_FINDING),
    ("a relative settings file is read", "    if not expand(text).is_absolute():\n", "    if False:\n", RELATIVE),
    ("a night with only reused requests continues", '    go = bool(d["inputs"])\n', '    go = bool(d["inputs"] or d["reused"])\n',
     "a_night_with_only_reused_requests_is_ok_and_does_not_continue"),
    ("a night with only reused requests is empty", '("ok" if has_request else "empty")', '("ok" if go else "empty")',
     "a_night_with_only_reused_requests_is_ok_and_does_not_continue"),
    ("a night with a reused request and a new input does not continue", '    go = bool(d["inputs"])\n',
     '    go = bool(d["inputs"] and not d["reused"])\n', "a_night_with_a_reused_request_and_a_new_input_continues"),
    ("a settings file that is not text is not refused", "    if text is None:\n        return None, NO_SETTINGS_FILE\n", "",
     SETTINGS_NOT_TEXT),
    ("a settings file that is not text gets other words", "return None, NO_SETTINGS_FILE", 'return None, "the settings file is not text"',
     SETTINGS_NOT_TEXT),
    ("a check that could not run counts only before the first request", "        if checked:\n", "        if checked and not ready:\n",
     "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("the variants check word is read before the runner's answer is unwrapped", "        checked = word_of(check)\n",
     "        checked = word_of(checks.get(fid))\n", "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("the variants check is not unwrapped", "        check = step_output(checks.get(fid))\n", "        check = checks.get(fid)\n",
     "a_night_where_each_check_failed_is_not_a_quiet_night"),
    ("the approval path is found in the report_dir of the input", "    path = approval_path(doc, config, report_dir)\n",
     '    path = approval_path(doc, config, report_dir or doc.get("report_dir") or None)\n', REPORT_DIR),
    ("a relative settings file gets other words", "return None, SETTINGS_RELATIVE", 'return None, "the settings file must be absolute"', RELATIVE),
    ("a report_dir in the input is not refused", '(REPORT_DIR_IN_INPUT if "report_dir" in doc else None)', "None", REPORT_DIR),
    ("a report_dir is refused only when it is text", '(REPORT_DIR_IN_INPUT if "report_dir" in doc else None)',
     '(REPORT_DIR_IN_INPUT if isinstance(doc.get("report_dir"), str) and doc["report_dir"] else None)', REPORT_DIR),
    ("the approval path reads the report_dir of the input", 'folder = Path(report_dir or config.get("report_dir", "reports"))',
     'folder = Path(doc.get("report_dir") or report_dir or config.get("report_dir", "reports"))', REPORT_DIR),
    ("a step output with no known word is no word", 'return None if isinstance(status, str) and status in ("ok", "empty") else "error"',
     "return None", NO_WORD),
    ("a status that is no text is no word", 'return None if isinstance(status, str) and status in ("ok", "empty") else "error"',
     'return None if not isinstance(status, str) or status in ("ok", "empty") else "error"', NO_WORD),
    ("ok and empty are failures", 'return None if isinstance(status, str) and status in ("ok", "empty") else "error"', 'return "error"', NO_WORD),
    ("empty is a failure", 'status in ("ok", "empty") else "error"', 'status == "ok" else "error"', NO_WORD),
    ("the depth of a record counts a scalar as one more level", SCALAR_PLUS_ONE,
     "        else:\n            deepest = max(deepest, depth + 1)\n            continue\n", DEPTH_LIMIT),
    ("the depth of a record is read from the last child of each list and object only", CHILDREN,
     "        pending.extend((child, depth) for child in list(children)[-1:])\n", DEPTH_LIMIT),
    ("the re-dump skips the first entry", DUMP, DUMP.replace('"requests": entries}', '"requests": entries[1:]}'), DEEP_WRITE),
    ("the investigation of one investigation skips step_output",
     'inv = step_output(entry.get("investigation")) if isinstance(entry, dict) else None',
     'inv = entry.get("investigation") if isinstance(entry, dict) else None', NO_WORD),
    ("a status word in another letter case is a good word", 'return None if isinstance(status, str) and status in ("ok", "empty") else "error"',
     'return None if isinstance(status, str) and status.casefold() in ("ok", "empty") else "error"', NO_WORD),
    ("a failure word in another letter case is kept as it is given", "    if isinstance(status, str) and status in mc.WORST_FIRST:\n",
     "    if isinstance(status, str) and status.casefold() in mc.WORST_FIRST:\n", NO_WORD),
    ("a status word with spaces at the ends is a good word", 'return None if isinstance(status, str) and status in ("ok", "empty") else "error"',
     'return None if isinstance(status, str) and status.strip().casefold() in ("ok", "empty") else "error"', NO_WORD),
    ("an investigation id is matched without regard to letter case", '        elif e["finding_id"] not in ids:\n',
     '        elif e["finding_id"].casefold() not in {i.casefold() for i in ids}:\n', NO_FINDING),
    ("an investigation id is matched without its end spaces", '        elif e["finding_id"] not in ids:\n',
     '        elif e["finding_id"].strip() not in ids:\n', NO_FINDING),
    ("a status word with spaces at the ends is a good word, spaces only",
     'return None if isinstance(status, str) and status in ("ok", "empty") else "error"',
     'return None if isinstance(status, str) and status.strip() in ("ok", "empty") else "error"', NO_WORD),
    ("an investigation id is matched with strip and casefold", '        elif e["finding_id"] not in ids:\n',
     '        elif e["finding_id"].strip().casefold() not in {i.strip().casefold() for i in ids}:\n', NO_FINDING),
    ("the first investigation is not checked", "    for n, e in enumerate(invs, 1):\n", "    for n, e in list(enumerate(invs, 1))[1:]:\n", NO_FINDING),
    ("the first finding is not checked", 'for n, f in enumerate(findings, 1) if not (isinstance(f, dict) and isinstance(f.get("id"), str))]',
     'for n, f in list(enumerate(findings, 1))[1:] if not (isinstance(f, dict) and isinstance(f.get("id"), str))]', NO_ID),
    ("a settings path is checked before the home folder is expanded", "    if not expand(text).is_absolute():\n",
     "    if not Path(text).is_absolute():\n", HOME_CASE),
    ("any text that starts with ~ is a home folder path", '    if text.startswith(("~/", "~\\\\")):\n', '    if text.startswith("~"):\n', RELATIVE),
    ("a blank settings path skips the check", "    if not expand(text).is_absolute():\n",
     "    if text.strip() and not expand(text).is_absolute():\n", RELATIVE),
    ("the settings path is not stripped", 'return named.strip() if isinstance(named, str) else None', 'return named if isinstance(named, str) else None', HOME_CASE),
    ("a settings path with a lone surrogate is opened, so it reads as missing", "    if LONE_SURROGATE.search(text):\n", "    if False:\n",
     "a_lone_surrogate_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build"),
    ("a settings path with a lone surrogate is only checked when it is absolute, so a relative one gets the relative reason",
     "    if LONE_SURROGATE.search(text):\n", "    if LONE_SURROGATE.search(text) and expand(text).is_absolute():\n",
     "a_lone_surrogate_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build"),
    ("a settings path with a NUL is opened, so it reads as missing", '    if "\\x00" in text:\n', "    if False:\n",
     "a_nul_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build"),
    # #184 item 3 (field-2, plant E4): a path with a lone surrogate and a NUL gets the NUL reason, as approval_decide gives it, so the surrogate check must not come first
    ("a settings path with a NUL and a lone surrogate gets the surrogate reason, because that check is made first", '    if "\\x00" in text:\n',
     '    if "\\x00" in text and not LONE_SURROGATE.search(text):\n', "a_nul_in_the_settings_file_path_is_a_precondition_in_prepare_and_in_build"),
    # #347, part 1: a parameterized query is tested through sp_executesql with its compiled values.
    ("the refusal of a query with parameters is put back (the switch is off)", "    names = split[0] if split else None\n",
     "    names = split[0] if split else None\n    if names is not None:\n        return \"the query has parameters, and the fix test does not read compiled values yet\", None, None\n",
     WRAP),
    ("a DECLARE of local variables takes the place of sp_executesql",
     "    return \"EXECUTE sys.sp_executesql N'\", f\"', N'{quoted(item['parameters'])}', {values};\"\n",
     "    return \"DECLARE \" + item[\"parameters\"] + \"; \", \"; -- \" + values\n", WRAP),
    ("a SET DATEFORMAT line is put back in front of the batch", "    return \"EXECUTE sys.sp_executesql N'\", f\"',",
     "    return \"SET DATEFORMAT ymd;\\nEXECUTE sys.sp_executesql N'\", f\"',", WRAP),
    ("the body is not doubled", "    return head + quoted(text) + tail\n", "    return head + text + tail\n", QUOTES),
    ("a string value is doubled again", "        return value\n    return None\n", "        return quoted(value)\n    return None\n", QUOTES),
    ("the parameter list is not doubled", "N'{quoted(item['parameters'])}'", "N'{item['parameters']}'", WRAP),
    ("the brackets of a number are not taken off", "        if m:\n            return m.group(1)\n", "        if m:\n            return value\n",
     "a_compiled_value_in_each_accepted_form_is_written_to_the_batch"),
    ("the parameters are written in another order", "in dates)}\" for p in source[\"parameters\"])",
     "in dates)}\" for p in reversed(source[\"parameters\"]))", "the_wrapper_writes_the_parameters_in_the_order_of_the_query"),
    ("a query with no parameter list is wrapped", '    if "parameters" not in item:\n        return text\n', "    if False:\n        return text\n",
     "a_query_with_no_parameter_list_is_tested_as_it_is"),
    ("the original is not split from its list", '        variants_input["original_sql"], variants_input["parameters"] = split[2], split[1]\n',
     '        variants_input["parameters"] = split[1]\n', "the_input_of_query_variants_holds_the_body_and_the_parameter_list"),
    ("a quote in the list is split", "    if \"'\" in inner:\n", "    if False:\n", SPLIT),
    ("a query with a list and no body is split", "    if not body.strip():\n", "    if False:\n", SPLIT),
    ("a stored request is compared with the body, not the wrapped original",
     'stored_matches(stored[fid], fid, source, variant_text(variants_input, source, variants_input["original_sql"]), settings)',
     'stored_matches(stored[fid], fid, source, variants_input["original_sql"], settings)', RERUN),
    ("the stored original of a parameterized query is not compared",
     'payload["variants"][0] == {"variant_id": 1, "variant_name": "original", "variant_sql": sql}', "True", STORED_PLAIN),
    ("a stored variant is checked as it is wrapped", '        bodies = [body_of(v["variant_sql"], item, source) for v in variants]\n',
     '        bodies = [v["variant_sql"] for v in variants]\n', RERUN),
    ("a stored body keeps its doubled quotes", "    return middle.replace(\"''\", \"'\")\n", "    return middle\n", RERUN),
    ("a stored variant with a single quote is unwrapped", "    if \"'\" in middle.replace(\"''\", \"\"):\n", "    if False:\n", RERUN),
    ("a stored variant is not checked for the head of the batch", "not text.startswith(head) or ", "", RERUN),
    # Each pattern of a compiled value loosened, and a value matched at its start only: each must let a refused value through.
    ("a bare number is a value", 'NUMBER_VALUE = re.compile(r"\\((-?', 'NUMBER_VALUE = re.compile(r"\\(?(-?', FORMS),
    ("the end of a number is not read", '(?:e[+-][0-9]+)?)\\)")', '(?:e[+-][0-9]+)?)\\)?")', FORMS),
    ("a number may hold digits of other scripts", 'NUMBER_VALUE = re.compile(r"\\((-?[0-9]+', 'NUMBER_VALUE = re.compile(r"\\((-?\\d+', FORMS),
    ("an exponent may hold any text", "(?:e[+-][0-9]+)?)", "(?:e[^)]*)?)", FORMS),
    ("money may hold any text", 'MONEY_VALUE = re.compile(r"\\((\\$-?[0-9]+(?:\\.[0-9]+)?)\\)")', 'MONEY_VALUE = re.compile(r"\\((\\$[^)]*)\\)")', FORMS),
    ("a string may hold a quote that is not doubled", "STRING_VALUE = re.compile(r\"N?'(?:[^']|'')*'\")", "STRING_VALUE = re.compile(r\"N?'.*'\")", FORMS),
    ("a guid may hold any text", "GUID_VALUE = re.compile(r\"\\{guid'[0-9A-Fa-f]{8}", "GUID_VALUE = re.compile(r\"\\{guid'[^']*'\\}|\\{guid'[0-9A-Fa-f]{8}", FORMS),
    ("a binary value may hold any text", 'BINARY_VALUE = re.compile(r"0x[0-9A-Fa-f]*")', 'BINARY_VALUE = re.compile(r"0x.*")', FORMS),
    ("null may be in lower case", "or value == NULL_VALUE:", "or value.upper() == NULL_VALUE:", FORMS),
    ("a number is matched at its start only", "        m = form.fullmatch(value)\n", "        m = form.match(value)\n", FORMS),
    ("a string is matched at its start only", "    if STRING_VALUE.fullmatch(value) or", "    if STRING_VALUE.match(value) or", FORMS),
    # #347, the reviews of the first build (field-1 and field-2). A value that the plan may have cut.
    ("a string as long as the plan keeps passes", ">= STRING_KEPT", "> STRING_KEPT", CUT_CASE),
    ("a binary as long as the plan keeps passes", "len(value) - 2 >= BINARY_DIGITS_KEPT", "len(value) - 2 > BINARY_DIGITS_KEPT", CUT_CASE),
    ("a string is counted with its doubled quotes", '.replace("\'\'", "\'").encode("utf-16-le", "surrogatepass"))',
     '.encode("utf-16-le", "surrogatepass"))', CUT_CASE),
    ("the first character of a string with no N is not counted", 'value.index("\'") + 1:-1]', "2:-1]", CUT_CASE),
    ("a long string is not looked at",
     '        return len(value[value.index("\'") + 1:-1].replace("\'\'", "\'").encode("utf-16-le", "surrogatepass")) // 2 >= STRING_KEPT\n',
     "        return False\n", CUT_CASE),
    # #347, round 2: the plan keeps 256 UTF-16 units, so a value with characters past U+FFFF is cut sooner.
    ("a string is counted in code points", '.encode("utf-16-le", "surrogatepass")) // 2 >= STRING_KEPT', ") >= STRING_KEPT", UNITS_CASE),
    ("a string is counted in UTF-8 bytes", '.encode("utf-16-le", "surrogatepass")) // 2 >= STRING_KEPT', '.encode("utf-8")) >= STRING_KEPT', UNITS_CASE),
    ("a lone surrogate stops the step", '.encode("utf-16-le", "surrogatepass")) // 2', '.encode("utf-16-le")) // 2', SURROGATE_CASE),
    ("a long binary is not looked at", "    return bool(BINARY_VALUE.fullmatch(value)) and len(value) - 2 >= BINARY_DIGITS_KEPT\n", "    return False\n", CUT_CASE),
    ("the cut check is not made", "        if cut:\n", "        if False:\n", CUT_CASE),
    # A datetime and a smalldatetime value is written with a T, and no SET DATEFORMAT is needed.
    ("a datetime value is written with its space", '            return value.replace(" ", "T", 1)\n', "            return value\n", ACCEPTED),
    ("a datetime value may be any string", "        if DATETIME_VALUE.fullmatch(value):\n", "        if STRING_VALUE.fullmatch(value):\n", DATETIME_CASE),
    ("NULL is refused for a datetime parameter", "        return value if value == NULL_VALUE else None\n", "        return None\n", ACCEPTED),
    ("datetime2 is read as datetime", 'if kind in DATE_TYPES}', 'if kind and kind.startswith("datetime")}', ACCEPTED),
    ("smalldatetime is not read as datetime", 'DATE_TYPES = frozenset(("datetime", "smalldatetime"))', 'DATE_TYPES = frozenset(("datetime",))', ACCEPTED),
    ("the brackets of a type name are not read", r'(?:\[([^\]]*)\]|([A-Za-z_]', '(?:([A-Za-z_]', ACCEPTED),
    ("a type is read in lower case only", '", re.IGNORECASE)', '")', TYPE_CASE),
    ("a type name is not put in lower case", "(t.group(1) if t.group(1) is not None else t.group(2)).lower()",
     "(t.group(1) if t.group(1) is not None else t.group(2))", ACCEPTED),
    # #347, round 2: a type that is not one of SQL Server's own is refused, and sys.datetime is the system type.
    ("a type that is not a system type passes", "        if foreign:\n", "        if False:\n", TYPE_CASE),
    ("every type name is a system type", "name if name in SYSTEM_TYPES else None", "name", TYPE_CASE),
    ("a name with a dot after it is read by its first part", r"(?![\w#@$]|\s*\.)", r"(?![\w#@$])", TYPE_CASE),
    ("a parameter with no type passes", "        t = TYPE_NAME.match(part[m.end(1):].lstrip())\n",
     "        t = TYPE_NAME.match(part[m.end(1):].lstrip() or 'int')\n", TYPE_CASE),
    ("a schema other than sys is read as sys", r"(?:(?:\[sys\]|sys)\s*\.\s*)?", r"(?:(?:\[\w+\]|\w+)\s*\.\s*)?", TYPE_CASE),
    ("a sys. in front of a type is not read", r"(?:(?:\[sys\]|sys)\s*\.\s*)?", "", SYS_CASE),
    ("the datetime names are not folded", "types.append((m.group(1).casefold(), name", "types.append((m.group(1), name", CAPS_CASE),
    ("a type that OUTPUT follows is not read", r"(?![\w#@$]|\s*\.)", r"(?=\s*(?:\(|$))", OUTPUT_CASE),
    ("a variable name has ASCII letters only", r'VARIABLE = re.compile(r"@[\w#@$]*")', r'VARIABLE = re.compile(r"@[A-Za-z0-9_#@$]*")', SIGN_CASE),
    ("a variable name has no # or $", r'VARIABLE = re.compile(r"@[\w#@$]*")', r'VARIABLE = re.compile(r"@[\w@]*")', SIGN_CASE),
    ("a variable name has no second @", r'VARIABLE = re.compile(r"@[\w#@$]*")', r'VARIABLE = re.compile(r"@[\w#$]*")', SIGN_CASE),
    ("a string that ends on the last character is open", "                if j < 0:\n", "                if j < 0 or j + 1 >= len(body):\n", END_CASE),
    ("every parameter is written as a datetime", "p['name'].casefold() in dates)}", "True)}", ACCEPTED),
    ("a string that looks like a date is written with a T whatever the type", "        return value\n    return None\n",
     '        return re.sub(r"(?<=[0-9]{4}-[0-9]{2}-[0-9]{2}) (?=[0-9]{2}:)", "T", value)\n    return None\n', ACCEPTED),
    ("a datetime parameter is checked as any other", "n.casefold() not in dates and sql_value(given[n.casefold()]) is None]",
     "sql_value(given[n.casefold()]) is None]", DATETIME_CASE),
    ("a bad datetime value passes", "        if bad_dates:\n", "        if False:\n", DATETIME_CASE),
    # A variable that is not in the list, and the text that the scan does not read.
    ("a variable that is not in the list passes", "        if unlisted:\n", "        if False:\n", UNLISTED_CASE),
    ("a body that cannot be read passes", '            return "the query text cannot be read for its variables", None, None\n', "            unlisted = []\n", NO_READ_CASE),
    ("a string is read for its variables", '        if ch in "\'\\"[":\n', '        if ch in "\\"[":\n', STILL),
    ("a double-quoted name is read for its variables", '        if ch in "\'\\"[":\n', '        if ch in "\'[":\n', STILL),
    ("a bracketed name is read for its variables", '        if ch in "\'\\"[":\n', '        if ch in "\'\\"":\n', STILL),
    ("a doubled ] ends a bracketed name", "                if body[j + 1:j + 2] == close:\n", "                if False:\n", STILL),
    ("a line comment is read for its variables", '        elif body.startswith("--", i):\n', "        elif False:\n", STILL),
    ("a line comment runs to the end of the text", "            i = m.start() if m else len(body)\n", "            i = len(body)\n", UNLISTED_CASE),
    ("a line comment ends at a line feed only", 'LINE_END = re.compile(r"[\\r\\n]")', 'LINE_END = re.compile(r"\\n")', UNLISTED_CASE),
    ("a comment does not nest", '                depth += 1 if m.group() == "/*" else -1\n', "                depth -= 1\n", UNLISTED_CASE),
    ("a block comment is read for its variables", '        elif body.startswith("/*", i):\n', "        elif False:\n", STILL),
    ("an @@ name is read as a variable", ' and not token.startswith("@@")', "", UNLISTED_CASE),
    ("a variable is compared with its letter case", "token.casefold() not in listed and", "token not in names and", UNLISTED_CASE),
    ("a variable is listed each time it stands", " and token.casefold() not in seen", "", UNLISTED_CASE),
    ("an open quote or bracket is no error", '                    raise ValueError("a quote or a bracket is not closed")\n', "                    return found\n", NO_READ_CASE),
    ("an open comment is no error", '                    raise ValueError("a comment is not closed")\n', "                    return found\n", NO_READ_CASE),
    # The list.
    ("two list names that differ in letter case pass", "        if len({n.casefold() for n in names}) != len(names):\n", "        if False:\n", CASE_CLASH),
    ("a /* comment in the list is split", '    if "--" in inner or "/*" in inner:\n', '    if "--" in inner:\n', COMMENT_LIST),
    ("a -- comment in the list is split", '    if "--" in inner or "/*" in inner:\n', '    if "/*" in inner:\n', COMMENT_LIST),
    # The wrapped route (#470): a backslash before a line break in the original, the list or a compiled value.
    ("the original of a wrapped query is not read for the pair", '        for what, part in (("original text", split[2]), ("parameter list", split[3])):\n',
     '        for what, part in (("parameter list", split[3]),):\n', BS_ORIGINAL_CASE),
    ("the parameter list is read with its ends trimmed", '        for what, part in (("original text", split[2]), ("parameter list", split[3])):\n',
     '        for what, part in (("original text", split[2]), ("parameter list", split[1])):\n', BS_LIST_CASE),
    ("every backslash in the original is refused", "if check_variants.BACKSLASH_BREAK.search(part):", 'if "\\\\" in part:', BS_ORIGINAL_CASE),
    ("the parameter list is not read for the pair", '        for what, part in (("original text", split[2]), ("parameter list", split[3])):\n',
     '        for what, part in (("original text", split[2]),):\n', BS_LIST_CASE),
    ("a compiled value is not read for the pair", "        if joined:\n", "        if False:\n", BS_VALUE_CASE),
    ("only the first compiled value is read for the pair", "joined = [n for n in names if ", "joined = [n for n in names[:1] if ", BS_VALUE_CASE),
    ("every backslash in a compiled value is refused", "check_variants.BACKSLASH_BREAK.search(given[n.casefold()])",
     '"\\\\" in given[n.casefold()]', BS_VALUE_CASE),
    ("a compiled value is read by the key of the data, not by the folded name", "check_variants.BACKSLASH_BREAK.search(given[n.casefold()])",
     'check_variants.BACKSLASH_BREAK.search(raw.get(n, ""))', BS_VALUE_CASE),
    # Issue 336: the clock at the call. AT_IMPORT is what a clock read once at import holds (set on the plant's module below).
    ("a build given no now takes the clock read once at import", "else datetime.now(timezone.utc)", "else AT_IMPORT",
     "a_build_given_no_now_reads_the_clock_once_at_the_call"),
    ("each request is made with its own read of the clock", '"now": mc.iso_z(now)})', '"now": mc.iso_z(datetime.now(timezone.utc))})',
     "a_build_given_no_now_reads_the_clock_once_at_the_call"),
    ("a build given no now takes the earlier of a read at import and a read at the call", "else datetime.now(timezone.utc)",
     "else min(AT_IMPORT, datetime.now(timezone.utc))", "a_build_given_no_now_reads_the_clock_once_at_the_call"),
    ("a build given no now takes the later of a read at import and a read at the call", "else datetime.now(timezone.utc)",
     "else max(AT_IMPORT, datetime.now(timezone.utc))", "a_build_given_no_now_reads_the_clock_once_at_the_call"),
]

# The same kind of list for mc_common.py, which both commands run through: (name of the defect, text in mc_common.py, its replacement,
# the case that must catch it). Each is run with a copy of mc_common in place of the real one in a copy of build_approvals.py.
MC_PLANTS = [
    ("a message that UTF-8 cannot encode is printed as it is, so prepare raises", '        text.encode("utf-8")\n', "        pass\n",
     "a_message_that_holds_a_lone_surrogate_is_printed_as_json_by_prepare"),
    ("a message that UTF-8 cannot encode is printed as it is, so build raises", '        text.encode("utf-8")\n', "        pass\n",
     "a_message_that_holds_a_lone_surrogate_is_printed_as_json_by_build"),
]


def run_case(mod, name, settings=SETTINGS):
    env = Env(settings)
    try:
        CASES[name](mod, env)
    finally:
        env.close()


class Cases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module(SOURCE, "build_approvals_real")

    def test_the_unchanged_code_passes_every_case(self):
        for name in CASES:
            with self.subTest(case=name):
                run_case(self.mod, name)

    def test_every_case_has_a_planted_defect(self):
        every = set(c for *_, c in PLANTS) | set(c for *_, c in MC_PLANTS)
        self.assertEqual(sorted(every - set(CASES)), [])
        self.assertEqual(sorted(set(CASES) - every), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        src = SOURCE.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            for n, (what, old, new, case) in enumerate(PLANTS):
                with self.subTest(plant=what):
                    self.assertEqual(src.count(old), 1, f"the planted text of {what!r} must occur once")
                    path = Path(tmp) / f"plant{n}.py"
                    path.write_text(src.replace(old, new), encoding="utf-8")
                    mod = load_module(path, f"build_approvals_plant{n}")
                    mod.AT_IMPORT = mod.datetime.now(timezone.utc)
                    with self.assertRaises(Exception, msg=f"{what!r} passed {case}"):
                        run_case(mod, case)

    def test_each_planted_defect_of_mc_common_fails_the_case_that_names_it(self):
        src = (cb.MC / "mc_common.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            for n, (what, old, new, case) in enumerate(MC_PLANTS):
                with self.subTest(plant=what, case=case):
                    self.assertEqual(src.count(old), 1, f"the planted text of {what!r} must occur once")
                    path = Path(tmp) / f"mc_plant{n}.py"
                    path.write_text(src.replace(old, new), encoding="utf-8")
                    plant = load_module(path, f"mc_common_plant{n}")
                    plant.HERE = mc_common.HERE
                    mod = load_module(SOURCE, f"build_approvals_mc_plant{n}")
                    mod.mc = plant
                    with self.assertRaises(Exception, msg=f"{what!r} passed {case}"):
                        run_case(mod, case)


class CommandLine(unittest.TestCase):
    def test_the_two_commands_run_as_the_runner_runs_them(self):
        env = Env()
        self.addCleanup(env.close)
        import subprocess
        # The command line reads the real config.json, so only the answer for a bad command and a bad run key is checked here.
        bad = subprocess.run([sys.executable, str(SOURCE), "nope"], capture_output=True, cwd=str(cb.MC.parents[1]))
        self.assertEqual(bad.returncode, 1)
        for command in ("prepare", "build"):
            r = subprocess.run([sys.executable, str(SOURCE), command], input=json.dumps({"run_key": "n8n-1-x"}).encode(),
                               capture_output=True, cwd=str(cb.MC.parents[1]))
            out = json.loads(r.stdout.decode("utf-8"))
            self.assertEqual((r.returncode, out["status"], out["continue"]), (1, "precondition", False), command)


if __name__ == "__main__":
    unittest.main()
