"""The record of a stop in a workflow file (#148, rule 3): {step, status, outcome}, for the step whose `continue` was not true.

A step that gave an answer has its status in it. A call that failed under continue_on_error answers {"error": ...} with no status,
and a step that did not run answers nothing, so both read as status error with outcome null (GW9). The outcome is the step's own,
the `outcome` of its output when that is a word, else null. With raise_when_failed (a stop before start_run, which ends the run)
a stop with any status but ok or empty fails the job, and a clean stop ends it with {"stopped": outcome} (GW14). `earlier` is the
stop of the run that finish_run was sent (run_stop's), for the one raise of finish_run_stopped: when it is a failure the message
adds it after the refusal (#280). The answer and `earlier` come as one JSON text each (workflow_flow.data) that this step parses.
It decides nothing about the check itself.
"""
import json

CLEAN = ("ok", "empty")


def words(step, status, outcome):
    """How the flow says that a step stopped the run: the same words for the ledger's refusal and for the stop that came before it."""
    return f"{step} stopped the run with status {status}" + (f", outcome {outcome}" if outcome else "")


def main(step: str, answer=None, raise_when_failed: bool = False, decision_outcome: bool = False, earlier=None):
    answer, earlier = (None if x is None else json.loads(x) for x in (answer, earlier))
    status = answer.get("status") if isinstance(answer, dict) else None
    if not isinstance(status, str):
        status = "error"
    output = answer.get("output") if isinstance(answer, dict) else None
    outcome = output.get("outcome") if isinstance(output, dict) else None
    if not isinstance(outcome, str):
        outcome = None
    # GW35 (#148): start_run answers already_succeeded as a decision, with no outcome of its own. With decision_outcome (the stop
    # of start_run, which ends the run) that decision is the outcome of the clean stop, so the run ends with already_succeeded.
    if decision_outcome and outcome is None and isinstance(output, dict) and output.get("decision") == "already_succeeded":
        outcome = "already_succeeded"
    record = {"step": step, "status": status, "outcome": outcome}
    if raise_when_failed and status not in CLEAN:
        message = words(step, status, outcome)
        # #280: finish_run is sent the stop of the run, and a refusal after a failed stop (a ledger database that is down fails the
        # write and then finish_run) keeps the refusal and adds that stop, so the job does not name only the ledger
        if isinstance(earlier, dict) and earlier.get("status") not in CLEAN:
            message += f". The run had stopped before that: {words(earlier.get('step'), earlier.get('status'), earlier.get('outcome'))}"
        raise RuntimeError(message)
    return {"stop": record, "stopped": outcome}
