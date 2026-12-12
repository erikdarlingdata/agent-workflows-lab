"""The end of an `effect` entry of a workflow file (GW31 of #148): what the entry answers and the stop it makes, if any. The answer
is the answer of the ledger call or entry that ended it, with `stop` (the {step, status, outcome} record or null), `stopped` (its
outcome) and `go_on` (true when the run goes on past the effect) added. Four modes:
  begin   begin_step did not say go: already_done and in_progress stop with status ok and the outcome of `stops`, `stale` counts as
          in_progress, and a refused call or an unknown decision stops with status error and outcome ledger_failed.
  finish  finish_step ended the effect: a call that went on makes no stop, a refused one stops with ledger_failed.
  around  an `around` entry stopped, and `step` is its id: the record is stop_record.py's. `finish` is the answer of the finish_step
          that was sent for it, or null when none was. A refused one replaces the stop with ledger_failed.
With raise_when_failed (a list that ends the run at a stop, approval.then) a stop with any status but ok or empty fails the job.
`ids` holds the answers of the `around` entries that ran, by id, and is added to the answer so that a path after the effect reads an
around entry as it reads any earlier entry (an entry that did not run is not in it, and reads as null). It is kept under the one
key `around` of the answer (#255, AROUND_KEY of workflow_flow.py), apart from the answer's own keys and from stop, stopped and
go_on, so an around entry named like one of them is not shadowed. `around` comes last, so it replaces nothing of the answer.
The answer, `finish` and `ids` come as one JSON text each (workflow_flow.data) that this step parses.
It decides nothing about the check itself."""
import json

CLEAN = ("ok", "empty")
LEDGER_FAILED = "ledger_failed"


def goes_on(answer):
    output = answer.get("output") if isinstance(answer, dict) else None
    return isinstance(output, dict) and output.get("continue") is True


def main(mode: str, effect: str, step: str, answer=None, finish=None, stops=None, raise_when_failed: bool = False, ids=None):
    answer, finish, ids = (None if x is None else json.loads(x) for x in (answer, finish, ids))
    output = answer.get("output") if isinstance(answer, dict) and isinstance(answer.get("output"), dict) else {}
    failed = {"step": effect, "status": "error", "outcome": LEDGER_FAILED}
    if mode == "begin":
        decision = {"already_done": "already_done", "in_progress": "in_progress", "stale": "in_progress"}.get(
            output.get("decision") if output.get("status") == "ok" else None)
        record = {"step": effect, "status": "ok", "outcome": (stops or {}).get(decision)} if decision else failed
    elif mode == "finish":
        record = None if goes_on(answer) else failed
    else:
        status = answer.get("status") if isinstance(answer, dict) else None
        status = status if isinstance(status, str) else "error"
        outcome = output.get("outcome") if isinstance(output.get("outcome"), str) else None
        record = {"step": step, "status": status, "outcome": outcome}
        if finish is not None and not goes_on(finish):
            record = failed
    if record is not None and raise_when_failed and record["status"] not in CLEAN:
        raise RuntimeError(f"{record['step']} stopped the run with status {record['status']}"
                           + (f", outcome {record['outcome']}" if record["outcome"] else ""))
    unit = {**(answer if isinstance(answer, dict) else {}), "stop": record, "stopped": record["outcome"] if record else None,
            "go_on": record is None}
    if isinstance(ids, dict):
        unit["around"] = ids
    return unit
