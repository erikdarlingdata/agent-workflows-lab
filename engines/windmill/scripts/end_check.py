"""Whether the stop of `parts` was made by an entry with on_false end (GW34 of #148): `ends` holds the ids of those entries. The run
then goes straight to finish_run and no entry of `report` runs. A stop of any other entry, or no stop, gives false. The stop comes as
one JSON text (workflow_flow.data) that this step parses. It decides nothing about the check itself."""
import json


def main(stop=None, ends=None):
    stop = None if stop is None else json.loads(stop)
    return {"ends": isinstance(stop, dict) and stop.get("step") in (ends or [])}
