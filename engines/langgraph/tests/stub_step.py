"""A stand-in for the steps of the runner that need a server, a model login or Lite: `stub_step.py <step name>`.

It reads the body on standard input, appends {"step", "body"} to $STUB_DIR/calls.jsonl, and writes an answer in the
shape of the component's own test data. A file $STUB_DIR/fail-<step name> makes it crash with no JSON, so the runner
answers `error`. The steps that need no server run for real (tests/record_step.py), so the answers here feed real
components:
- the collection log has a successful run every 5 minutes;
- the investigation cites a number that is in its tool data and proposes a fix with what, why and how_to_test;
- query-variants answers as the runner writes an agent step that answered, with one variant: the shape of `ran()` and
  `one()` in components/query-variants/test_check_variants.py, and the variant is that file's G1 rewrite of its ORIGINAL
  (the same text as SQL in engines/morning-check/tests/test_build_approvals.py, which the test's Lite replay holds);
- fix-test answers in the shape of `fix_test_output()` in engines/morning-check/tests/test_write_report_fixes.py, with
  that file's ROW1 and ROW2, for the request and run key of its body. `stub_step.py fix-test none` is the other fix-test
  answer: status `precondition`, continue false, no variants, so a report written from it says that no fix test ran a
  variant (steps-no-server.json uses it, because the first run runs no query and its report must not say that one did);
- the report write with the ledger writes the body it got to a file, which stands for the report, and answers
  `findings_complete` as ledger_step.py does: true only when that body's build is complete by write_report.py's own rule
  and that body's history did not fail by its history_failed (#418, #494), with `history_failed` beside it;
- the server list (morning-check-list-servers, which interpreter.py calls for workflows/morning-check.json) answers as
  engines/morning-check/list_servers.py does for the body it got, with no token to hide: the servers of the replay's
  list_servers answer and a row for each server and collector. The stub exits 0, so the runner's answer has exit_code 0.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import call_log

name = sys.argv[1]
NO_FIX_TEST = name == "fix-test" and sys.argv[2:] == ["none"]  # `stub_step.py fix-test none`: see the fix-test answer below
body = json.loads(sys.stdin.read() or "null")
d = Path(os.environ["STUB_DIR"])
call_log.append({"step": name, "body": body}, d)  # under the call log's lock (#719)
if (d / f"fail-{name}").exists():
    sys.stderr.write("stub: planted crash\n")
    sys.exit(3)

# components/query-variants/test_check_variants.py: G1, and v() and ran() for the answer.
G1 = ("WITH x AS (SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656) "
      "SELECT x.Id FROM x ORDER BY x.Score DESC")
# engines/morning-check/tests/test_write_report_fixes.py: ROW1, ROW2 and fix_test_output().
ROW1 = {"variant_id": 1, "variant_name": "original", "results_match": "original", "result_rows": 50, "missing_rows": None,
        "extra_rows": None, "cpu_ms_avg": 2, "cpu_ms_min": 2, "duration_ms_avg": 1, "duration_ms_min": 1,
        "duration_vs_original": 1.0, "error_message": None}
ROW2 = dict(ROW1, variant_id=2, variant_name="rewrite", results_match="yes", missing_rows=0, extra_rows=0)


def collection_log(b):
    """Lite's log of one collector for the window, a successful run every 5 minutes (Lite is not on the box)."""
    end = datetime.fromisoformat(b["window_end"].replace("Z", "+00:00"))
    hours = int(b["window_hours"])
    runs = [{"collector": b["collector"], "collection_time": (end - timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "duration_ms": 100, "rows_collected": 1, "status": "SUCCESS", "error_message": None}
            for i in range(1, hours * 12 + 2)]
    return {"server": b["server"], "collector_name": b["collector"], "hours_back": hours, "effective_start": None,
            "window_truncated": False, "truncated": False, "run_count": len(runs), "runs": runs}


def investigation(b):
    """A model's answer for one finding (no model login on the box), citing a number that its tool data holds."""
    finding = (b or {}).get("finding") or {}
    server = finding.get("server")
    return {"status": "ok", "continue": True,
            "result": {"finding_id": finding.get("id"), "status": "ok", "summary": "There were 2 blocked process reports.",
                       "evidence": [{"tool": "get_blocked_process_reports", "field": "reports_returned", "value": 2}],
                       "proposed_fix": {"what": "Add an index for the test scan.", "why": "The waits came from one scan.",
                                        "how_to_test": "Compare waits on a copy."}},
            "cost_usd": 0, "tool_data_truncated": False,
            "tool_data": [{"tool": "get_blocked_process_reports", "input": {"server_name": server, "hours_back": 12, "as_of": finding.get("window_end")},
                           "result": {"reports_returned": 2}, "is_error": False}]}


ok = {"status": "ok", "continue": True}
if name == "morning-check-read-collection-log":
    a = {**ok, "collection_log": collection_log(body)}
elif name == "investigation-step":
    a = investigation(body)
elif name == "query-variants":
    a = {**ok, "result": {"variants": [{"variant_name": "a", "variant_sql": G1, "why": "Test why."}]}, "cost_usd": 0.01,
         "messages": []}
elif name == "fix-test" and NO_FIX_TEST:
    # The first-run steps file (steps-no-server.json) has no fix test. The answer is the one a fix test gives when its
    # settings stop it, so the record says that no fix test ran a variant, whatever the student's own settings file holds.
    a = {"status": "precondition", "continue": False, "already_done": False,
         "reasons": ["this steps file has no fix test (steps-no-server.json); nothing ran"], "variants": [], "matching": [],
         "run_key": body.get("run_key"), "request_id": body.get("request_id")}
elif name == "fix-test":
    a = {**ok, "already_done": False, "reasons": [], "variants": [ROW1, ROW2], "matching": [2],
         "run_key": body.get("run_key"), "request_id": body.get("request_id")}
elif name == "morning-check-write-report-with-ledger":
    path = d / "report.json"
    path.write_text(json.dumps(body, indent=1), encoding="utf-8")
    # findings_complete as ledger_step.py adds it to a write: the real rules of write_report.py, read from this body's build and
    # history. It is the word of the night, so a failed history makes it false (#494 item 5).
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "morning-check"))
    from write_report import findings_complete, history_failed, history_of  # noqa: E402
    failed = history_failed(history_of(body.get("history")))
    a = {**ok, "md_path": str(path), "run_key": body.get("run_key"),
         "findings_complete": findings_complete(body) and not failed, "history_failed": failed}
elif name == "morning-check-list-servers":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "morning-check"))
    import list_servers  # noqa: E402
    a = list_servers.run(body, {"expected_collectors": None})
elif name in ("morning-check-run-ledger", "run-ledger"):
    a = ok
else:
    sys.stderr.write(f"stub: no stub for {name}\n")
    sys.exit(4)
print(json.dumps(a))
