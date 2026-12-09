"""The real decide step, with its clock behind the engine's: what the three engines' wiring tests share (#576).

The engine reads the end of its wait at wait_until, which is 60 seconds after the latest expires_at. A decide step whose clock is
80 seconds behind the engine's reads that moment as 20 seconds before expires_at. `decide_outcomes` runs the real step on that
clock, with the fields that an engine's wiring gives it for a wait with no answer, and returns the outcome of each request.
"""
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

MC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MC))
import approval_decide  # noqa: E402
import mc_common as mc  # noqa: E402

gate = approval_decide.gate
CREATED = datetime(2026, 1, 15, 3, 12, 44, tzinfo=timezone.utc)
OWNER = "test.approver"
RUN_KEY = "2026-01-15T06Z"
BEHIND = timedelta(seconds=80)
MARGIN = timedelta(seconds=60)


def decide_outcomes(wiring, requests=2):
    """The outcome of each of `requests` requests that the real decide gives for the input {requests, **wiring}, with its clock
    80 seconds behind the end of the wait. `wiring` is what the engine's wiring gives besides the requests: jwt_payload,
    authorization and wait_ran_out as that wiring writes them."""
    items, expires = [], None
    for n in range(1, requests + 1):
        action = {"kind": "compare_query_variants", "target": "test-instance/CopyDb",
                  "payload": {"finding_id": "f1", "runs": 3,
                              "variants": [{"variant_id": 1, "variant_name": "original", "variant_sql": f"SELECT {n};"}]}}
        built = gate.request({"action": action, "run_key": RUN_KEY, "resume_url": "http://127.0.0.1:8080/resume/1234",
                              "approvers": [OWNER], "expires_in_minutes": 120, "now": CREATED.strftime("%Y-%m-%dT%H:%M:%SZ")})
        assert built["status"] == "ok", built
        items.append({"finding_id": f"finding-{n}", "request": built["request"], "shows": "text for the approver"})
        expires = gate.parse_time(built["request"]["expires_at"], "expires_at", [])
    now = expires + MARGIN - BEHIND  # the engine's wait_until is MARGIN after the last expires_at
    with tempfile.TemporaryDirectory() as folder:
        results = Path(folder) / "results"
        results.mkdir()
        settings = Path(folder) / "fix-test.json"
        settings.write_text(
            '{"approver_key_owner": "%s", "server": "test-instance", "result_dir": %s}' % (OWNER, json.dumps(str(results))),
            encoding="utf-8")
        config = {**mc.load_config(), "fix_test": {"settings_file": str(settings), "runs": 3}}
        out = approval_decide.run({"requests": items, **wiring}, config, now=now)
    return [d["outcome"] for d in out["decisions"]]
