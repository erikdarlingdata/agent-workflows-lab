"""The one stop that finish_run gets (rule 7 of #148): the stop of `parts` if there is one, else the stop of `report`. Both are the
{step, status, outcome} record of stop_record.py or null. `report` is the answer of the report step, or null when it did not
run, so that finish_run gets both keys it requires. `failed` is true for a stop with any status but ok or empty, and `message`
says it, for the job that ends the run after finish_run. It decides nothing about the check itself."""

CLEAN = ("ok", "empty")


def main(parts_stop=None, report_stop=None, report=None):
    stop = parts_stop if isinstance(parts_stop, dict) else report_stop if isinstance(report_stop, dict) else None
    failed = stop is not None and stop.get("status") not in CLEAN
    message = f"{stop.get('step')} stopped the run with status {stop.get('status')}" if failed else None
    return {"stop": stop, "failed": failed, "message": message, "report": report if isinstance(report, dict) else None}
