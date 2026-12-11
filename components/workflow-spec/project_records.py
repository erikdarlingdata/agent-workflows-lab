"""The reference of the trimmed form of a loop in `in` (#276): project(records, keep, drop, where).

A workflow file may give a step the records of a loop with each record cut down:
`{"path": <loop id>, "keep": [<name>, ...], "drop": [<dotted path>, ...], "where": {"field": <dotted path>, "equals": <path>}}`
(check_workflow.py, rule path-in-trim). Every engine trims its records its own way (a Python function, the JavaScript of a Windmill
flow, an n8n expression), and each engine's test compares what it gives with this function on the same records. The rules, which
every engine matches byte for byte:

- `records` that is not a list (null, when the loop did not run) comes back as it is, whatever keep, drop and where hold. Without
  `where`, a record that is not a dict is kept as it is.
- `where` runs first, and keep and drop cut the records that are left. `where` is `(field_parts, value)`: `field_parts` is the dotted
  field split into its names, and `value` is what `equals` read in the file (None when it did not resolve). A record stays when it is
  a dict, the field reaches a string through dicts, and `value` is a string equal to it. The test is exact string equality: no case
  folding and no trimming. A record that is not a dict stays out, and so does one whose field is missing, is not a string, or is
  reached through something that is not a dict. When `value` is not a string no record stays and the result is [].
- `keep` filters the keys of a record, in the record's own order and not keep's, and never adds a key that the record lacks.
- `drop` removes the last part of each dotted path. A part that is missing, or that is not a dict, changes nothing, and the
  siblings of the removed key stay.
- The order of the records is kept.

The input is never changed: each dict along a drop path is copied, and nothing is deleted in place.
"""


def project(records, keep=None, drop=None, where=None):
    """The records of a loop with those that fail where left out, then cut to the names of keep and without the paths of drop.
    See the module text for the rules."""
    if not isinstance(records, list):
        return records
    if where is not None:
        records = records_where(records, where[0], where[1])
    return [project_record(record, keep, drop) for record in records]


def records_where(records, field_parts, value):
    """The records whose field (the names of field_parts, one inside the other) is a string equal to value. A value that is not a string gives []."""
    if not isinstance(value, str):
        return []
    return [record for record in records if field_equals(record, field_parts, value)]


def field_equals(record, field_parts, value):
    """True when the field is reached through dicts and is a string equal to value, by exact string equality."""
    for part in field_parts:
        if not isinstance(record, dict) or part not in record:
            return False
        record = record[part]
    return isinstance(record, str) and record == value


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
