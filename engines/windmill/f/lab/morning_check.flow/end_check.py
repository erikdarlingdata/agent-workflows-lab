"""Whether the stop of `parts` was made by an entry with on_false end (GW34 of #148): `ends` holds the ids of those entries. The run
then goes straight to finish_run and no entry of `report` runs. A stop of any other entry, or no stop, gives false. It decides
nothing about the check itself."""


def main(stop=None, ends=None):
    return {"ends": isinstance(stop, dict) and stop.get("step") in (ends or [])}
