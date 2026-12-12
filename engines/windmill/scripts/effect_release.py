"""Whether a stop at an `around` entry of an effect frees the effect's key (GW31 of #148): true when the outcome of the stopped
entry (the `outcome` of its output, as stop_record.py reads it) is one of the effect's `release_on`. Any other stop leaves the key
begun, because the effect may have happened. The answer comes as one JSON text (workflow_flow.data) that this step parses. It decides
nothing about the check itself."""
import json


def main(answer=None, release_on=None):
    answer = None if answer is None else json.loads(answer)
    output = answer.get("output") if isinstance(answer, dict) else None
    outcome = output.get("outcome") if isinstance(output, dict) else None
    return {"release": isinstance(outcome, str) and outcome in (release_on or [])}
