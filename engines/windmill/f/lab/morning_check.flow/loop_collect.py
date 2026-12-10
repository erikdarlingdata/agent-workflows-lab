"""The `key` and `collect` of a for_each (#148, section 2), after its loop. `records` is the list of records of loop_record.py. With
`key_path` (a dotted path from the record, such as v.finding_id) the result is an object that maps each record's key to the
record, or with `collect` to only that id's answer. With `collect` and no key it is the list of those answers. It decides nothing."""


def read(record, path):
    value = record
    for name in path.split("."):
        value = value.get(name) if isinstance(value, dict) else None
    return value


def main(records: list, key_path: str = None, collect: str = None):
    kept = [(r, r.get(collect) if collect else r) for r in records or []]
    if key_path is None:
        return [answer for _, answer in kept]
    return {str(read(record, key_path)): answer for record, answer in kept}
