"""The effect key of an `effect` entry of a workflow file (GW31 of #148): the prefix, then the value that the file's `key` path reads.
The ledger takes a key that is text, so a value that is no text gives null, and the ledger refuses the call (the interpreter of
LangGraph does the same). It decides nothing about the check itself."""


def main(prefix: str = "", value=None):
    return {"key": prefix + value if isinstance(value, str) else None}
