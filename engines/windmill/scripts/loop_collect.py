"""The `key` and `collect` of a for_each (#148, section 2), after its loop. `records` is the list of records of loop_record.py. With
`key_path` (a dotted path from the record, such as v.finding_id) the result is an object that maps each record's key to the
record, or with `collect` to only that id's answer. With `collect` and no key it is the list of those answers. A key that is not text
is written as its JSON text (5 as "5", true as "true", a missing key as "null"), as the LangGraph interpreter writes it and as n8n
spells a number, a boolean and null as an object key. The records come as one JSON text (workflow_flow.data) that this step parses.
It decides nothing."""
import json


def read(record, path):
    value = record
    for name in path.split("."):
        value = value.get(name) if isinstance(value, dict) else None
    return value


def main(records: str, key_path: str = None, collect: str = None):
    records = None if records is None else json.loads(records)
    kept = [(r, r.get(collect) if collect else r) for r in records or []]
    if key_path is None:
        return [answer for _, answer in kept]
    return {key if isinstance(key, str) else json.dumps(key): answer for record, answer in kept for key in [read(record, key_path)]}
