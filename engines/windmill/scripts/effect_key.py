"""The effect key of an `effect` entry of a workflow file (GW31 of #148): the prefix, then the value that the file's `key` path reads.
The ledger takes a key that is text, so a value that is no text gives null, and the ledger refuses the call (the interpreter of
LangGraph does the same). The value comes as one JSON text (workflow_flow.data) that this step parses, so the key is never an argument
that the worker could read as a reference to a variable. It decides nothing about the check itself."""
import json


def main(prefix: str = "", value=None):
    value = None if value is None else json.loads(value)
    return {"key": prefix + value if isinstance(value, str) else None}
