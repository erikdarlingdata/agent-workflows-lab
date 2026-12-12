"""Gives back its input, so that a flow step can hold fields that later steps read, like an n8n Set step. The fields
are made by the input expression of the step in the flow, which gives them as one JSON text (workflow_flow.data) that this step
parses. A constant of the flow (null, {} or []) is not text and is given back as it is. It decides nothing."""
import json


def main(value=None):
    return json.loads(value) if isinstance(value, str) else value
