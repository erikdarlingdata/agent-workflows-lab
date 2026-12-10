"""The record that one item of a for_each leaves (#148, section 2): {<as>: item, <id>: answer or null} for each id of the loop's
`do` list, in order. `answers` holds the answers that the item got to (a step that did not run has no key, so it reads null).
It decides nothing."""


def main(as_name: str, item, ids: list, answers: dict = None):
    answers = answers or {}
    return {as_name: item, **{i: answers.get(i) for i in ids}}
