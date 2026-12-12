"""The record that one item of a for_each leaves (#148, section 2): {<as>: item, <id>: answer or null} for each id of the loop's
`do` list, in order. `answers` holds the answers that the item got to (a step that did not run has no key, so it reads null).
The item and the answers come as one JSON text each (workflow_flow.data) that this step parses. It decides nothing."""
import json


def main(as_name: str, item, ids: list, answers=None):
    item = None if item is None else json.loads(item)
    answers = (None if answers is None else json.loads(answers)) or {}
    return {as_name: item, **{i: answers.get(i) for i in ids}}
