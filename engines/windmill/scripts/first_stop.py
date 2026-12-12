"""The one stop that finish_run gets (rule 7 of #148, GW23): the first failure of the run if there is one, else the first clean stop.
A stop with status ok or empty is clean and any other status is a failure. `parts` runs before `report`, so a failure of `report`
replaces a clean stop of `parts` (a failed report write after a clean stop in parts must reach the ledger as the night's stop), and
nothing replaces a failure. Both stops are the {step, status, outcome} record of stop_record.py or null. `report` is the answer of
the report step, or null when it did not run, so that finish_run gets both keys it requires. `failed` is true when the chosen stop
is a failure, and `message` says it, for the job that ends the run after finish_run. Each input comes as one JSON text
(workflow_flow.data) that this step parses. It decides nothing about the check itself."""
import json

CLEAN = ("ok", "empty")


def main(parts_stop=None, report_stop=None, report=None):
    parts_stop, report_stop, report = (None if x is None else json.loads(x) for x in (parts_stop, report_stop, report))
    stops = [s for s in (parts_stop, report_stop) if isinstance(s, dict)]
    failures = [s for s in stops if s.get("status") not in CLEAN]
    stop = failures[0] if failures else stops[0] if stops else None
    failed = stop is not None and stop.get("status") not in CLEAN
    message = f"{stop.get('step')} stopped the run with status {stop.get('status')}" if failed else None
    return {"stop": stop, "failed": failed, "message": message, "report": report if isinstance(report, dict) else None}
