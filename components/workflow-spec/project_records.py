"""The reference of the trimmed form of a loop in `in` (#276): project(records, keep, drop).

A workflow file may give a step the records of a loop with each record cut down:
`{"path": <loop id>, "keep": [<name>, ...], "drop": [<dotted path>, ...]}` (check_workflow.py, rule path-in-trim). Every engine
trims its records its own way (a Python function, the JavaScript of a Windmill flow, an n8n expression), and each engine's test
compares what it gives with this function on the same records. The rules, which every engine matches byte for byte:

- `records` that is not a list (null, when the loop did not run) comes back as it is. A record that is not a dict is kept as it is.
- `keep` filters the keys of a record, in the record's own order and not keep's, and never adds a key that the record lacks.
- `drop` removes the last part of each dotted path. A part that is missing, or that is not a dict, changes nothing, and the
  siblings of the removed key stay.
- The order of the records is kept.

The input is never changed: each dict along a drop path is copied, and nothing is deleted in place.
"""


def project(records, keep=None, drop=None):
    """The records of a loop cut to the names of keep, then without the paths of drop. See the module text for the rules."""
    if not isinstance(records, list):
        return records
    return [project_record(record, keep, drop) for record in records]


def project_record(record, keep, drop):
    if not isinstance(record, dict):
        return record
    if keep is not None:
        names = set(keep)
        record = {key: value for key, value in record.items() if key in names}
    for path in drop or ():
        record = without_path(record, path.split("."))
    return record


def without_path(value, parts):
    """value without the last part of the path: a copy of each dict on the way down, and value itself when the path is not there."""
    if not isinstance(value, dict) or parts[0] not in value:
        return value
    if len(parts) == 1:
        return {key: part for key, part in value.items() if key != parts[0]}
    inner = without_path(value[parts[0]], parts[1:])
    if inner is value[parts[0]]:
        return value
    return {key: (inner if key == parts[0] else part) for key, part in value.items()}
